"""Read-only projection of a same-issue checkpoint onto a pinned local base."""

from collections import defaultdict
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
import re
import sqlite3

from experiments.proposal_intake.release import Access, Approval, Result, release

from . import _cites_result, _latest, _owner, _private, _restricted
from .tree import _git, changed_paths, observe, valid_revision


def _entries(workspace, revision, paths):
    # Mixing a directory with a descendant makes ls-tree list unrelated siblings.
    by_depth = defaultdict(list)
    for path in paths:
        by_depth[path.count("/")].append(path)
    for group in by_depth.values():
        # Even 64 maximum-length paths plus SHA-256 metadata fit under 32 KiB.
        for offset in range(0, len(group), 64):
            batch = group[offset:offset + 64]
            data = _git(workspace, "ls-tree", "-lz", "--full-tree", revision, "--", *batch)
            if data and not data.endswith("\0"):
                raise ValueError("incomplete tree")
            yield from filter(None, data.split("\0"))


def _files(workspace, revision, paths):
    # -l also asks Git for the blob size. A missing object is not a valid input.
    files = {}
    for entry in _entries(workspace, revision, paths):
        metadata, path = entry.split("\t")
        if path in paths:
            files[path] = metadata if re.fullmatch(
                r"100(?:644|755) blob [a-f0-9]{40}(?:[a-f0-9]{24})? +[0-9]+", metadata
            ) else None
    return files


def _compare(workspace, saved, current, paths):
    """Check the actual investigated commit, which may differ from its base."""
    base, revision = saved["base"], saved["revision"]
    try:
        _git(workspace, "merge-base", "--is-ancestor", base, current)
        if sorted(changed_paths(workspace, base, revision)) != saved["changed_paths"]:
            raise ValueError("inconsistent saved paths")
        before = _files(workspace, revision, paths)
        after = _files(workspace, current, paths)
    except (ValueError, OSError):
        return {path: "history_unavailable" for path in paths}

    reasons = {}
    for path in paths:
        if not before.get(path):
            reasons[path] = "input_unverified"
        elif path not in after:
            reasons[path] = "input_removed"
        elif not after[path]:
            reasons[path] = "input_unverified"
        elif before[path] != after[path]:
            reasons[path] = "input_changed"
    return reasons


@dataclass(frozen=True)
class ReleaseEvidence:
    """Private dispatcher inputs for one citation, never checkpoint fields."""
    attempt: str
    repository: str
    approval: Approval
    result: Result
    access: Access


def _admitted(ref, grants, attempt, repository, recipient, destination, now):
    proof = grants.get(ref) if type(grants) is dict else None
    if (not isinstance(proof, ReleaseEvidence) or proof.attempt != attempt
            or proof.repository != repository or not isinstance(proof.access, Access)
            or proof.access.recipient != recipient or proof.access.destination != destination):
        return False
    decision = release(proof.result, approval=proof.approval, current=proof.access, now=now)
    return decision == {"status": "released", "result_ref": ref}


def _brief(workspace, record, tree, current, *, attempt, recipient, destination, grants, now):
    brief = dict(current=None, observations={}, rerun={}, renew_approvals=[])
    if tree is None:
        return dict(brief, status="tree_unavailable")
    if current != tree["base"] or current != tree["revision"]:
        raise ValueError("expected the current base checkout")
    brief["current"] = current
    if record is None:
        return dict(brief, status="missing")
    saved = record["tree"]
    if not saved.get("repository") or not tree.get("repository"):
        return dict(brief, status="repository_unknown")
    if saved["repository"] != tree["repository"]:
        raise PermissionError("different repository")

    checks = {}
    for name, check in record["progress"]["checks"].items():
        if _cites_result(name):
            # Even the check name could disclose a different result. This
            # placeholder cannot collide with a valid public check ID.
            action = "renew_approvals" if check.get("kind") == "approval" else "renew_access"
            brief.setdefault(action, []).append("<redacted>")
        elif check.get("kind") == "approval":
            brief["renew_approvals"].append(name)
        elif _restricted(check) and not _admitted(
                check["evidence"], grants, attempt, saved["repository"], recipient,
                destination, now):
            brief.setdefault("renew_access", []).append(name)
        else:
            checks[name] = check

    paths = sorted({path for check in checks.values() if check["evidence"] is not None
                    for path in check.get("inputs", [])})
    dirty = saved["dirty"] or tree["dirty"]
    reasons = _compare(workspace, saved, current, paths) if paths and not dirty else {}
    for name, check in checks.items():
        if "inputs" not in check:
            brief["rerun"][name] = "inputs_unknown"
        elif check["evidence"] is None:
            brief["rerun"][name] = "evidence_missing"
        elif dirty:
            brief["rerun"][name] = "dirty_tree"
        else:
            reason = next((reasons[p] for p in check["inputs"] if p in reasons), None)
            if reason:
                brief["rerun"][name] = reason
            elif _restricted(check):
                # Release admits only the reference, never the private verdict.
                brief.setdefault("released", {})[name] = check["evidence"]
            else:
                brief["observations"][name] = {
                    "result": check["result"], "evidence": check["evidence"]
                }
    return dict(brief, status="assessed")


def resume(root: Path, attempt: str, *, current: str, base="main",
           recipient=None, destination=None, grants=None):
    """Read without initializing lease state or entering an expired workspace."""
    with _resuming(root, attempt, current=current, base=base, recipient=recipient,
                   destination=destination, grants=grants) as brief:
        return brief


@contextmanager
def _resuming(root, attempt, *, current, base, recipient, destination, grants, issue=None):
    """Fence the entire projection, including any assignment rendering."""
    if not valid_revision(current):
        raise ValueError("expected full commit ID")
    root = Path(root).resolve()
    _private(root)
    database = root / "leases.sqlite"
    if database.is_symlink() or not database.is_file():
        raise PermissionError("expected local lease database")
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        # Release the read lock during Git I/O, then fence expiry and new saves.
        with db:
            db.execute("BEGIN")
            if issue is not None and _owner(db, attempt) != issue:
                raise PermissionError("assignment issue does not match lease")
            record = _latest(db, root, attempt)
            # _latest requires a live lease against this same clock snapshot.
            now, = db.execute("SELECT minute FROM clock").fetchone()
        workspace = root / attempt
        brief = _brief(workspace, record, observe(workspace, base), current,
                       attempt=attempt, recipient=recipient, destination=destination,
                       grants=grants, now=now)
        yield brief
        with db:
            db.execute("BEGIN")
            if record != _latest(db, root, attempt):
                raise ValueError("checkpoint changed during resume")
            if (issue is not None or "released" in brief) and db.execute(
                    "SELECT minute FROM clock").fetchone() != (now,):
                raise ValueError("release tick changed during resume")
