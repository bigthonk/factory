"""Diagnose one authorized worktree from a current private owner export."""
import argparse
from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
import re
import stat

from dispatcher.plan import fields, integer, unique
from scheduling.refill.report import age, problem
from .progress import diagnose, identifier, validate


MINUTE = 60_000_000_000
READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
# The batch reader can bound each observation without sharing counters.
before_access = ContextVar("before_access", default=lambda: None)


@contextmanager
def directory(path, parent=None):
    before_access.get()()
    fd = os.open(path, READ | os.O_DIRECTORY, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def parts(path):
    names = path.split("/")
    if any(not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}", name) for name in names):
        raise ValueError("invalid relative path")
    return names


@contextmanager
def parent_of(root, path):
    *parents, leaf = parts(path)
    fd = os.dup(root)
    try:
        for name in parents:
            before_access.get()()
            child = os.open(name, READ | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd, leaf
    finally:
        os.close(fd)


def read(path, parent=None, private=False, *, binary=False):
    before_access.get()()
    fd = os.open(path, READ, dir_fd=parent)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("expected regular file")
        if private and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise ValueError("expected private export")
        data = source.read(65537)
        if len(data) > 65536 or os.fstat(fd).st_ctime_ns != info.st_ctime_ns:
            raise ValueError("oversized or unstable input")
        return (data if binary else data.decode("utf-8")), info


def revision(oid):
    if not isinstance(oid, str) or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", oid):
        raise ValueError("expected full object ID")
    return oid


def head(git, common):
    value, info = read("HEAD", git)
    if value.startswith("ref: refs/heads/"):
        with parent_of(common, value[5:].rstrip("\n")) as (parent, leaf):
            value, info = read(leaf, parent)
    return revision(value.rstrip("\n")), info.st_mtime_ns


def git_head(root, workspace, common):
    # Never discover a parent repository or follow an arbitrary gitdir pointer.
    if common is None:
        with directory(".git", root) as git:
            return head(git, git)
    pointer, _ = read(".git", root)
    name = os.path.basename(pointer.rstrip("\n"))
    parts(name)
    expected = os.path.join(common, "worktrees", name)
    if pointer.rstrip("\n") != "gitdir: " + expected:
        raise ValueError("unauthorized Git directory")
    with directory(common) as shared, directory("worktrees", shared) as entries, \
            directory(name, entries) as git:
        if (read("gitdir", git)[0].rstrip("\n") != os.path.join(workspace, ".git")
                or read("commondir", git)[0].rstrip("\n") != "../.."):
            raise ValueError("unbound worktree")
        return head(git, shared)


def artifact_time(root, path):
    with parent_of(root, path) as (parent, leaf):
        before_access.get()()
        info = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("unsupported artifact")
        return info.st_mtime_ns


def artifacts(root, export, oid, changed):
    """Only the authorized files and a change from the stage baseline count."""
    if export["artifacts"] is None:
        return None
    start = export["started_ns"]
    events = []
    if oid != export["base_head"]:
        if changed <= start:
            raise ValueError("undated HEAD change")
        events.append(changed)
    for path in export["artifacts"]:
        modified = artifact_time(root, path)
        if modified > start:
            events.append(modified)
    evidence = {}
    if events:
        minute = max(events) // MINUTE
        if minute > export["observed"]:
            raise ValueError("event after inventory")
        evidence["artifact"] = minute
    return evidence


def projection(export, now):
    fields(export, "owner", ("attempt_id", "generation", "workspace", "observed", "lease",
                             "launch", "heartbeat", "ownership_replies", "stage", "started_ns",
                             "base_head", "artifacts", "run_id", "ci"))
    integer(export["generation"], "generation")
    fields(export["workspace"], "workspace", ("device", "inode"))
    for value in export["workspace"].values():
        integer(value, "workspace")
    revision(export["base_head"])
    paths = export["artifacts"]
    if paths is not None:
        if not isinstance(paths, list):
            raise ValueError("invalid inventory")
        for path in paths:
            if not isinstance(path, str):
                raise ValueError("invalid artifact")
            parts(path)
    row = {key: export[key] for key in ("attempt_id", "observed", "lease", "launch",
                                       "heartbeat", "ownership_replies", "stage")}
    row.update(started=integer(export["started_ns"], "start") // MINUTE,
               exit=None, evidence=None, ci=None)
    validate(row, now)
    run, ci = export["run_id"], export["ci"]
    if row["stage"] not in ("implement", "check") or (
            row["stage"] != "check" and (run is not None or ci is not None)):
        raise ValueError("unexpected stage or run")
    if run is not None:
        identifier(run)
    if ci is not None:
        fields(ci, "check", ("attempt_id", "generation", "run_id", "head", "observed",
                             "running", "completed"), ("job",))
        if "job" in ci:
            job = ci["job"]
            fields(job, "job", ("repository", "run_attempt", "job_id"))
            identifier(job["repository"])
            integer(job["run_attempt"], "run attempt", 1)
            integer(job["job_id"], "job ID", 1)
        identifier(ci["attempt_id"])
        integer(ci["generation"], "generation")
        identifier(ci["run_id"])
        revision(ci["head"])
        observed = integer(ci["observed"], "check")
        if type(ci["running"]) is not bool:
            raise ValueError("invalid status")
        if ci["completed"] is not None and (
                ci["running"] or integer(ci["completed"], "completion") > observed):
            raise ValueError("invalid result")
    return row


def linked(ci, export, oid, started):
    return (ci is not None and ci["head"] == oid
            and all(ci[k] == export[k] for k in ("attempt_id", "generation", "run_id"))
            and started <= ci["observed"] <= export["observed"]
            and (ci["completed"] is None or ci["completed"] >= started))


def owns(root, export):
    info = os.fstat(root)
    return export["workspace"] == dict(device=info.st_dev, inode=info.st_ino)


def collect(root, workspace, common, export, row):
    try:
        oid, changed = git_head(root, workspace, common)
        try:
            evidence = artifacts(root, export, oid, changed)
        except (OSError, ValueError):
            evidence = None
        if (oid, changed) != git_head(root, workspace, common):
            return
    except (OSError, ValueError):
        return

    if row["stage"] == "check":
        ci = export["ci"]
        if not linked(ci, export, oid, row["started"]):
            return  # No coverage of this run's results.
        row["ci"] = dict(observed=ci["observed"], running=ci["running"])
        if evidence is not None and ci["completed"] is not None:
            evidence["check_result"] = ci["completed"]
    row["evidence"] = evidence


def observe(workspace, owner, attempt, generation, now, common=None, *, batch_keys=False):
    identifier(attempt)
    integer(generation, "generation")
    integer(now, "minute")
    unknown = dict(status="unknown_snapshot", missing="current_owner",
                   advice="Keep the hold and refresh the authorized owner export.")
    try:
        before, stamp = read(owner, private=True)
    except OSError:
        return unknown
    export = json.loads(before, object_pairs_hook=unique)
    row = projection(export, now)
    if attempt != row["attempt_id"] or generation != export["generation"]:
        return unknown
    lease = row["lease"]
    if problem(age(now, row["observed"])) or not lease or (
            lease["state"] != "active" or now >= lease["expires"]):
        return diagnose(row, now)

    try:
        with directory(workspace) as root:
            if not owns(root, export):
                return unknown
            collect(root, workspace, common, export, row)
            with directory(workspace) as current:
                if not owns(current, export):
                    return unknown
            after, final = read(owner, private=True)
            if (before != after or not os.path.samestat(stamp, final)
                    or stamp.st_ctime_ns != final.st_ctime_ns):
                return unknown
    except (OSError, ValueError):
        return unknown
    report = diagnose(row, now)
    # Only after both owner fences and the existing run, HEAD and freshness
    # checks. Keep private grouping keys out of the single-worker CLI.
    if batch_keys and (row["evidence"] is not None or report["ci"] == "running"):
        report["_workspace"] = (export["workspace"]["device"], export["workspace"]["inode"])
    if batch_keys and report["ci"] == "running" and "job" in export["ci"]:
        ci = export["ci"]
        job = ci["job"]
        report["_job"] = (job["repository"], ci["head"], ci["run_id"],
                          job["run_attempt"], job["job_id"])
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--common-dir", help="explicitly authorized shared Git directory")
    parser.add_argument("--owner", required=True, help="current private attempt export")
    parser.add_argument("--attempt", required=True)
    parser.add_argument("--generation", type=int, required=True)
    parser.add_argument("--minute", type=int, required=True)
    args = parser.parse_args()
    try:
        result = observe(os.path.abspath(args.workspace), args.owner, args.attempt,
                         args.generation, args.minute,
                         os.path.abspath(args.common_dir) if args.common_dir else None)
    except (ValueError, TypeError, OSError, RecursionError, OverflowError):
        parser.error("invalid observation inputs")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
