"""Local checkpoints for workers.leases. Only the dispatcher opens the lease root."""

import json
import os
import re
import stat

from workers.leases import Leases
from .tree import observe, valid_paths, valid_tree


LIMIT = 65536


def _label(value):
    return type(value) is str and re.fullmatch(r"[a-z][a-z0-9-]{0,39}", value)


def _cites_result(label):
    return re.search(r"evidence-[0-9]", label)


def _has_private_labels(progress):
    labels = [progress["next"], *progress["completed"], *progress["checks"]]
    return any(map(_cites_result, labels))


def _restricted(check):
    # A pre-existing citation has no proof of independent local provenance.
    return (check["evidence"] or "").startswith("evidence-")


def _validate(progress):
    if type(progress) is not dict or set(progress) != {"completed", "checks", "next"}:
        raise ValueError("expected structured progress")
    completed, checks = progress["completed"], progress["checks"]
    if (type(completed) is not list or len(completed) > 64 or not all(map(_label, completed))
            or len(set(completed)) != len(completed)
            or not _label(progress["next"]) or progress["next"] in completed
            or type(checks) is not dict or len(checks) > 64):
        raise ValueError("invalid progress")
    dependencies = set()
    for name, check in checks.items():
        if (not _label(name) or type(check) is not dict
                or not {"result", "evidence"} <= set(check)
                or check["result"] not in ("pass", "fail")):
            raise ValueError("invalid check")
        extra = set(check) - {"result", "evidence"}
        if extra == {"kind", "inputs"} and check["kind"] == "observation":
            if not check["inputs"] or not valid_paths(check["inputs"]):
                raise ValueError("invalid inputs")
            dependencies.update(check["inputs"])
        elif extra and not (extra == {"kind"} and check["kind"] == "approval"):
            raise ValueError("invalid check fields")
        evidence = check["evidence"]
        if evidence is not None and not (
            type(evidence) is str and re.fullmatch(r"(?:local|evidence)-[0-9]{1,10}", evidence)
        ):
            raise ValueError("invalid evidence reference")
    if len(dependencies) > 128:
        raise ValueError("too many dependencies")


def _unique(pairs):
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError("duplicate field")
    return result


def decode(data):
    if len(data) > LIMIT:
        raise ValueError("oversized checkpoint")
    return json.loads(data.decode("utf-8"), object_pairs_hook=_unique)


def _owner(db, attempt):
    if type(attempt) is not str or not re.fullmatch(r"[a-f0-9]{32}", attempt):
        raise PermissionError("invalid attempt")
    row = db.execute(
        """SELECT issue FROM attempts WHERE attempt_id = ? AND state = 'active'
           AND expires > (SELECT minute FROM clock)""", (attempt,)
    ).fetchone()
    if not row:
        raise PermissionError("inactive lease")
    return row[0]


def _private(root):
    info = root.stat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise PermissionError("expected a private lease root")


def _observe(leases, attempt, base):
    # Don't probe another workspace or hold up heartbeats while Git runs.
    _private(leases.root)
    with leases._transaction() as db:
        _owner(db, attempt)
    return observe(leases.root / attempt, base)


def _read(root, attempt):
    path = root / (attempt + ".json")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o077:
            raise PermissionError("unsafe checkpoint file")
        record = decode(stream.read(LIMIT + 1))
    if (type(record) is not dict or set(record) != {"attempt", "version", "tree", "progress"}
            or record["attempt"] != attempt or type(record["version"]) is not int
            or record["version"] < 1 or not valid_tree(record["tree"])):
        raise ValueError("invalid checkpoint")
    _validate(record["progress"])
    return record


def _publish(root, attempt, data):
    # One staging slot per attempt. A killed writer may leave it behind.
    stage = root / (attempt + ".pending")
    stage.unlink(missing_ok=True)
    fd = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(fd)
    os.replace(stage, root / (attempt + ".json"))
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def save(leases: Leases, attempt: str, *, version, tree, progress, base="main"):
    """Publish one full snapshot against the version and tree from handoff."""
    if type(version) is not int or version < 0 or not valid_tree(tree):
        raise ValueError("expected version and observed tree")
    _validate(progress)
    record = dict(attempt=attempt, version=version + 1, tree=tree, progress=progress)
    data = json.dumps(record, sort_keys=True).encode("ascii")
    snapshot = decode(data)
    _validate(snapshot["progress"])
    # Older snapshots can contain citations in step names. Read those
    # privately, but never publish a new snapshot with ambiguous labels.
    if _has_private_labels(snapshot["progress"]):
        raise ValueError("expected public progress labels")
    if _observe(leases, attempt, base) != snapshot["tree"]:
        raise ValueError("tree changed or unavailable")
    # The lease transaction serializes publication with advance, claim and finish.
    with leases._transaction() as db:
        _owner(db, attempt)
        current = _read(leases.root, attempt)
        if version != (current["version"] if current else 0):
            raise ValueError("stale checkpoint version")
        _publish(leases.root, attempt, data)
    return version + 1


def _latest(db, root, attempt):
    issue = _owner(db, attempt)
    candidates = db.execute(
        """SELECT attempt_id FROM attempts WHERE issue = ?
           AND (attempt_id = ? OR state = 'expired') ORDER BY retry DESC""",
        (issue, attempt),
    )
    for (source,) in candidates:
        if type(source) is not str or not re.fullmatch(r"[a-f0-9]{32}", source):
            raise ValueError("invalid checkpoint source")
        record = _read(root, source)
        if record:
            return record
    return None


def handoff(leases: Leases, attempt: str, *, base="main"):
    """Return the latest same-issue investigation, with explicit reuse status."""
    tree = _observe(leases, attempt, base)
    with leases._transaction() as db:
        record = _latest(db, leases.root, attempt)
        if record is None:
            return dict(status="missing", version=0, tree=tree, checkpoint=None, reasons=[])

    reasons = []
    source = record["attempt"]
    saved = record["tree"]
    if source != attempt:
        reasons.append("expired_lease")
    if saved["dirty"]:
        reasons.append("dirty_at_save")
    if tree is None:
        reasons.append("tree_unavailable")
    else:
        if tree.get("repository") != saved.get("repository"):
            reasons.append("changed_repository")
        if tree["dirty"]:
            reasons.append("dirty_tree")
        if tree["base"] != saved["base"]:
            reasons.append("changed_base")
        if tree["revision"] != saved["revision"]:
            reasons.append("changed_revision")
        if not reasons and tree["changed_paths"] != saved["changed_paths"]:
            reasons.append("changed_paths")
    # Raw history includes advice, results and approvals. Never provide a
    # second way to retrieve them around the replacement brief's policy gate.
    version = record["version"] if source == attempt else 0
    progress = record["progress"]
    if _has_private_labels(progress) or any(
            _restricted(check) or check.get("kind") == "approval"
            for check in progress["checks"].values()):
        reasons.append("requires_resume")
        record = None
    return dict(status="invalidated" if reasons else "reusable",
                version=version,
                tree=tree, checkpoint=record, reasons=reasons)
