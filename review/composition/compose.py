"""Try an operator's check on a disposable composition of trusted local branches."""

import argparse
import itertools
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile


class Unavailable(Exception):
    """The requested observation could not be made."""


def environment(home):
    # No inherited Git redirects, credentials, user config or relative PATH entries.
    return {
        "PATH": os.defpath,
        "HOME": str(home),
        "TMPDIR": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ALLOW_PROTOCOL": "",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_AUTHOR_NAME": "Composition",
        "GIT_COMMITTER_NAME": "Composition",
        "GIT_AUTHOR_EMAIL": "composition@example.invalid",
        "GIT_COMMITTER_EMAIL": "composition@example.invalid",
    }


def run(argv, cwd, env, timeout, *, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL):
    data = stdin if isinstance(stdin, bytes) else None
    with subprocess.Popen(
        argv, cwd=cwd, env=env, start_new_session=True,
        stdin=subprocess.PIPE if data is not None else stdin, stdout=stdout,
        stderr=subprocess.DEVNULL,
    ) as process:
        try:
            output, _ = process.communicate(data, timeout=timeout)
        finally:
            # Include ordinary children of the check, even if the leader exited.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        return process.returncode, output


def git(cwd, env, *args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, allow_one=False):
    code, output = run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "maintenance.auto=false", *args],
        cwd, env, 60, stdin=stdin, stdout=stdout,
    )
    if allow_one and code == 1:
        return None
    if code:
        raise Unavailable("git " + args[0] + " failed")
    return output.strip() if output is not None else None


def snapshot(root, names):
    """Export only history reachable from the pinned tips, without a remote."""
    env = environment(root)
    source = Path.cwd()
    if git(source, env, "rev-parse", "--is-shallow-repository") != b"false":
        raise Unavailable("shallow repository")
    if git(source, env, "config", "--get-regexp",
           r"^(extensions\.partialclone|remote\..*\.promisor)$", allow_one=True):
        raise Unavailable("partial repository")
    fmt = git(source, env, "rev-parse", "--show-object-format").decode("ascii")
    tips = {}
    for name in names:
        ref = "refs/heads/" + name
        git(source, env, "check-ref-format", ref)
        if git(source, env, "symbolic-ref", "-q", ref, allow_one=True):
            raise Unavailable("symbolic branch")
        try:
            oid = git(source, env, "show-ref", "--verify", "--hash", ref)
        except Unavailable:
            raise Unavailable("local branch unavailable: " + name) from None
        tips[name] = oid.decode("ascii")
    if len(set(tips.values())) != len(names):
        raise Unavailable("expected distinct branches and revisions")
    revisions = "".join(oid + "\n" for oid in tips.values()).encode("ascii")
    # A path argument to pack-objects stages files in the source object store
    # before renaming them, which also fails across filesystems.
    git(root, env, "init", "--template=", "--object-format=" + fmt, "snapshot")
    with tempfile.TemporaryFile(dir=root) as pack:
        git(source, env, "pack-objects", "--revs", "-q", "--stdout",
            stdin=revisions, stdout=pack)
        pack.seek(0)
        git(root / "snapshot", env, "index-pack", "--stdin", stdin=pack)
    return tips


def trial(root, tips, args, branches):
    """Use a new repository and home even for retries of a smaller subset."""
    with tempfile.TemporaryDirectory(dir=root) as folder:
        home = Path(folder)
        env = environment(home)
        repo = home / "repo"
        shutil.copytree(root / "snapshot", repo)
        git(repo, env, "checkout", "--detach", tips[args.base])
        for branch in branches:
            merged = git(repo, env, "merge", "--no-ff", "--no-edit", "-m", "Compose",
                         tips[branch], allow_one=True)
            if merged is None:
                if git(repo, env, "ls-files", "--unmerged"):
                    return {"status": "conflict", "at": branch}
                raise Unavailable("merge failed without unmerged entries")

        try:
            code, _ = run(args.command, repo, env, args.timeout)
        except subprocess.TimeoutExpired:
            raise Unavailable("check timed out") from None
        except OSError:
            raise Unavailable("cannot start check") from None
        if code < 0 or code in (124, 126, 127):
            return {"status": "inconclusive", "reason": "check interrupted or unavailable",
                    "exit": code}
        return {"status": "failed" if code else "clean", "exit": code}


def diagnose(branches, check, budget, report):
    """Only name a pair when both members passed separately on this base."""
    singles = {}
    at = report.get("at")
    if at:
        # Try the last merge against its immediate predecessors first.
        pairs = ((name, at) for name in reversed(branches[:branches.index(at)]))
    else:
        pairs = itertools.combinations(branches, 2)
    for pair in pairs:
        for name in reversed(pair) if at else pair:
            if name not in singles:
                if len(report["subsets"]) >= budget:
                    return "budget exhausted"
                singles[name] = check([name])
                report["subsets"].append(singles[name])
                if name == at and singles[name]["status"] != "clean":
                    if singles[name]["status"] == "inconclusive":
                        return "incomplete trials"
                    return "conflicting branch not clean alone"
        if any(singles[name]["status"] != "clean" for name in pair):
            continue
        if len(branches) == 2:
            result = report
        else:
            if len(report["subsets"]) >= budget:
                return "budget exhausted"
            result = check(list(pair))
            report["subsets"].append(result)
        if result["status"] == report["status"]:
            report["pair"] = list(pair)
            return "reproduced"
    if any(result["status"] == "inconclusive" for result in report["subsets"]):
        return "incomplete trials"
    return "no pair established"


def observe(action):
    try:
        return action()
    except Unavailable as exc:
        return {"status": "inconclusive", "reason": str(exc)}
    except subprocess.TimeoutExpired:
        return {"status": "inconclusive", "reason": "git timed out"}
    except (OSError, UnicodeError):
        return {"status": "inconclusive", "reason": "repository or workspace unavailable"}


def compose(args):
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder).resolve()
        tips = snapshot(root, [args.base, *args.branches])

        def check(branches):
            result = observe(lambda: trial(root, tips, args, branches))
            return dict(branches=branches, **result)

        report = check(args.branches)
        report.update(base=args.base, revisions=tips, subsets=[], pair=None)
        if report["status"] in ("conflict", "failed"):
            report["diagnosis"] = diagnose(args.branches, check, args.max_subsets, report)
        return report


def main(argv):
    parser = argparse.ArgumentParser(
        description=__doc__, epilog="Append -- COMMAND [ARG ...] after the branch names.",
        allow_abbrev=False,
    )
    parser.add_argument("--base", required=True, help="local base branch name")
    parser.add_argument("--max-subsets", type=int, choices=range(21), default=8)
    parser.add_argument("--timeout", type=int, default=60, help="seconds per check (1-3600)")
    parser.add_argument("branches", nargs="+", help="trusted local branch names in merge order")
    split = argv.index("--") if "--" in argv else len(argv)
    args = parser.parse_args(argv[:split])
    args.command = argv[split + 1:]
    if not args.command or not args.command[0]:
        parser.error("supply an operator-selected check after --")
    if len(args.branches) < 2:
        parser.error("supply at least two branches")
    if not 1 <= args.timeout <= 3600:
        parser.error("timeout must be between 1 and 3600 seconds")
    report = observe(lambda: compose(args))
    print(json.dumps(report, indent=2))
    return {"clean": 0, "conflict": 1, "failed": 1, "inconclusive": 2}[report["status"]]


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
