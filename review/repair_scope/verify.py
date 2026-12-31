"""Check a held repair against a separately reviewed Git snapshot, then route it."""

import argparse
from difflib import SequenceMatcher
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from review.route import entries, paths, route


class Unavailable(Exception):
    """We could not establish complete coverage."""


def git(repo, *args):
    # No inherited Git redirects, user config, lazy network access or replacement refs.
    env = {
        "PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_ALLOW_PROTOCOL": "",
        "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0",
    }
    try:
        return subprocess.run(
            ["git", "-c", "core.hooksPath=" + os.devnull, *args], cwd=repo, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=30, check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise Unavailable("local Git data unavailable") from None


def repository(repo):
    if not (Path(repo) / ".git").exists() or git(repo, "rev-parse", "--show-prefix") != b"\n":
        raise Unavailable("expected a repository root")
    if git(repo, "rev-parse", "--is-shallow-repository") != b"false\n":
        raise Unavailable("shallow history")
    keys = git(repo, "config", "--name-only", "--list", "-z").split(b"\0")
    if any(key == b"extensions.partialclone" or key.endswith(b".promisor") for key in keys):
        raise Unavailable("partial repository")
    return {b"sha1\n": 40, b"sha256\n": 64}.get(git(repo, "rev-parse", "--show-object-format"))


def commit(repo, size, oid, parent=None):
    if not oid or len(oid) != size or not re.fullmatch("[0-9a-f]+", oid):
        raise Unavailable("expected a full commit ID")
    if git(repo, "cat-file", "-t", oid) != b"commit\n":
        raise Unavailable("expected a commit")
    header = git(repo, "cat-file", "commit", oid).partition(b"\n\n")[0].split(b"\n")
    parents = [line[7:] for line in header if line.startswith(b"parent ")]
    if parent and parents != [parent.encode("ascii")]:
        raise Unavailable("expected one direct child of the held commit")
    return header[0]


def lines(repo, mode, oid):
    if mode == "000000":
        return []
    if mode not in ("100644", "100755"):
        return None
    data = git(repo, "cat-file", "blob", oid)
    if b"\0" in data:
        return None
    try:
        return data.decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError:
        return None


def delta(repo, base, tip):
    """Return all changed entries. Never use reported paths as pathspecs."""
    raw = git(repo, "diff-tree", "-r", "--raw", "-z", "--no-abbrev", "--no-commit-id",
              "--no-ext-diff", "--no-textconv", "--ignore-submodules=none",
              "--find-renames", base, tip, "--")
    records = iter(raw.split(b"\0"))
    result = []
    for header in records:
        if not header:
            break
        before, after, old, new, status = header[1:].decode("ascii").split()
        names = [next(records).decode("utf-8")]
        if status.startswith("R"):
            names.append(next(records).decode("utf-8"))
        change = dict(paths=names, kind=status[0], modes=[before, after], blobs=[old, new])
        left, right = lines(repo, before, old), lines(repo, after, new)
        if left is None or right is None:
            change["hunks"] = None
        else:
            change["hunks"] = [
                {"before": [i, j], "after": [k, end]}
                for op, i, j, k, end in SequenceMatcher(None, left, right, autojunk=False).get_opcodes()
                if op != "equal"
            ]
        result.append(change)
    return result


def inspect(repo, held, repaired, reviewed, plan, changes_by_id):
    report = dict(held=held, repaired=repaired, reviewed=reviewed, changes=None,
                  unreviewed=None, outside_plan=None, unreported=None, absent=None,
                  mismatches=[], unknown=[])
    problems, unknown = report["mismatches"], report["unknown"]
    planned = {path for names in plan.values() for path in names}
    declared = {path for names in changes_by_id.values() for path in names}
    if changes_by_id != plan:
        problems.append("reported changes differ from the plan")
    stage = "repository"
    try:
        size = repository(repo)
        stage = "held"
        commit(repo, size, held)
        stage = "repaired"
        actual = commit(repo, size, repaired, held)
        changes = report["changes"] = delta(repo, held, repaired)
        observed = {name for change in changes for name in change["paths"]}
        report["outside_plan"] = sorted(observed - planned)
        report["unreported"] = sorted(observed - declared)
        report["absent"] = sorted((planned | declared) - observed)
        if observed != planned or observed != declared:
            problems.append("changed paths differ from plan or report")
        if any(change["hunks"] is None for change in changes):
            unknown.append("binary, non-UTF-8 or non-regular change")
        stage = "reviewed"
        expected = commit(repo, size, reviewed, held)
        if actual != expected:
            problems.append("tree differs from reviewed patch")
        # Both deltas start at the held commit, so this residual includes omissions too.
        report["unreviewed"] = delta(repo, reviewed, repaired)
    except Unavailable as error:
        unknown.append(f"{stage}: {error}")
    except UnicodeDecodeError:
        unknown.append(f"{stage}: unsupported path encoding")
    report["scope_only"] = False if problems else (None if unknown else True)
    return report


def check(repo, held, repaired, reviewed, events):
    """Gate the existing verifier's statement. Never create or upgrade a verification."""
    decision = next((i for i, e in enumerate(events) if e.get("kind") == "adjudication"), None)
    if decision is None:
        raise ValueError("missing adjudication")
    prefix = route(events[:decision + 1], held_head=held)
    row, = prefix["issues"].values()
    if row["recommendation"] != "repair":
        raise ValueError("expected a valid repair disposition")
    plan = row["required_verification"]["repair"]
    planned = {key: item["paths"] for key, item in plan.items()}
    repair = next((e for e in events[decision + 1:] if e.get("kind") == "revised"), None)
    if not repair or repair.get("base") != held or repair.get("revision") != repaired:
        raise ValueError("expected a repair on these revisions")
    declared = {item["id"]: paths(item) for item in entries(repair, "changes")}
    evidence = inspect(repo, held, repaired, reviewed, planned, declared)
    gated = []
    for event in events:
        if event.get("kind") == "verification" and evidence["scope_only"] is not True:
            event = event.copy()
            if evidence["scope_only"] is False:
                event["scope_only"] = False
            elif event.get("scope_only") is True:
                del event["scope_only"]
        gated.append(event)
    result = route(gated, held_head=repaired)
    row, = result["issues"].values()
    return dict(evidence=evidence, recommendation=row["recommendation"],
                reason=row["reason"], escalation_owner=row["escalation_owner"],
                review_rounds_remaining=row["review_rounds_remaining"],
                unresolved=[item["id"] for item in row["unresolved"]])


def unique(pairs):
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("duplicate JSON key")
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--held", required=True)
    parser.add_argument("--repaired", required=True)
    parser.add_argument("--reviewed", help="full commit ID from the independent patch review")
    parser.add_argument("events", type=Path)
    args = parser.parse_args()
    try:
        with args.events.open(encoding="utf-8") as stream:
            events = [json.loads(line, object_pairs_hook=unique) for line in stream if line.strip()]
        if not all(isinstance(event, dict) for event in events):
            raise ValueError("expected event objects")
        result = check(args.repo, args.held, args.repaired, args.reviewed, events)
    except (ValueError, OSError, KeyError, RecursionError):
        print("Invalid or unavailable held repair history. Independent review required.",
              file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0 if result["evidence"]["scope_only"] is True else 1


if __name__ == "__main__":
    sys.exit(main())
