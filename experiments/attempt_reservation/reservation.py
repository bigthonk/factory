"""Private, local register bindings. No execution, scheduling or quota actions."""
from contextlib import contextmanager
from dataclasses import asdict
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat

from examples.exograph_retry_executor.executor import RETRY
from examples.proposal_roundtrip.roundtrip import PROJECT
from experiments.proposal_intake.__main__ import PREMISE
from experiments.proposal_intake.intake import Premise, check
from experiments.proposal_intake.release import Approval
from experiments.repeat_guard.guard import Proposal
from integrations.exograph.trial_closure.preview import Handoff, preview, preview_register
from integrations.exograph.trial_closure.register import Profile
from providers.contract import is_count, strict_json


_HEADER = b"register-reservations-v1\n"
_ERRORS = (AttributeError, KeyError, OSError, RecursionError, TypeError, ValueError)
_SAMPLE = object()


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _register_scope(profile, approval, attempt_id):
    """Bind the private review. Current authority and original lines are checked on replay."""
    if (not isinstance(profile, Profile) or approval.premise != PREMISE
            or profile.approval_id != approval.approval_id
            or profile.attempt_id != attempt_id or profile.result_ref != approval.result_ref
            or not isinstance(profile.audience, frozenset) or approval.recipient not in profile.audience
            or not isinstance(profile.projects, frozenset) or profile.destination not in profile.projects
            or not isinstance(profile.findings, tuple)
            or len(profile.findings) != len(PREMISE.sources)
            or len(set(profile.findings)) != len(profile.findings)
            or not all(isinstance(s, str) and s.strip() for s in (
                profile.vault, profile.day, profile.request_ref, *profile.findings,
                *profile.audience, *profile.projects))):
        raise ValueError
    # Canonicalize only sets. Finding order defines the private alias mapping.
    return dict(asdict(profile), audience=sorted(profile.audience), projects=sorted(profile.projects))


def _binding(approval, attempt_id, now, profile):
    """Pin the original release approval without copying prose or source records."""
    if (not isinstance(approval, Approval) or not isinstance(approval.premise, Premise)
            or not is_count(now) or not is_count(approval.expires_at)
            or now >= approval.expires_at
            or not all(isinstance(s, str) and s.strip()
                       for s in (approval.approval_id, approval.recipient))
            or not all(re.fullmatch("[0-9a-f]{32}", s) for s in (attempt_id, approval.result_ref))
            or attempt_id == approval.result_ref):
        raise ValueError

    premise, policy = approval.premise, approval.policy
    candidate = check(premise.proposal, premise=premise, policy=policy,
                      current=premise.sources).candidate
    if candidate is None or PROJECT not in policy.granted_projects:
        raise ValueError
    expected = Proposal(PROJECT, candidate.envelope, "duplicate-after-retry", "model-1",
                        RETRY, {s.ref: s.revision for s in premise.sources})
    if approval.proposal != expected:
        raise ValueError

    # The project, result and limits are explicit below. Pin the remaining
    # approval inputs too, including the original offer and ordered sources.
    scope = [approval.recipient, approval.expires_at, asdict(premise),
             policy.exploration, sorted(policy.granted_projects), sorted(policy.approved_tests),
             expected.candidate, expected.hypothesis_id, expected.model_version, RETRY]
    if profile is not _SAMPLE:
        scope.append(_register_scope(profile, approval, attempt_id))
    return dict(request=candidate.identity, attempt=attempt_id, result=approval.result_ref,
                destination=expected.project, max_minutes=policy.max_minutes,
                attempts=candidate.attempts, budget=asdict(candidate.budget),
                approval=_digest(approval.approval_id), scope=_digest(scope))


@contextmanager
def _ledger(path, *, create=False, write=False):
    path = Path(path)
    parent = path.parent.lstat()
    if (not path.is_absolute() or not stat.S_ISDIR(parent.st_mode)
            or parent.st_uid != os.geteuid() or parent.st_mode & 0o077):
        raise ValueError
    flags = os.O_RDWR | os.O_APPEND if write else os.O_RDONLY
    if create:
        flags |= os.O_CREAT | os.O_EXCL
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "a+b" if write else "rb") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.geteuid() or info.st_mode & 0o077):
            raise ValueError
        fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        stream.seek(0)
        yield stream
        if write:
            stream.flush()
            os.fsync(fd)


def initialize(path):
    """Create once in a trusted private directory. Never reset an existing file."""
    with _ledger(path, create=True, write=True) as stream:
        stream.write(_HEADER)
    parent = os.open(Path(path).parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


def _line(row):
    return (json.dumps([_digest(row), row], sort_keys=True) + "\n").encode()


def _rows(stream):
    """Reject a torn tail, corrupted record or ambiguous owner anywhere."""
    if stream.readline() != _HEADER:
        raise ValueError
    seen = set()
    rows = []
    for line in stream:
        _, row = strict_json(line.decode())
        if line != _line(row):
            raise ValueError
        _claim(seen, row)
        rows.append(row)
    return rows, seen


def _claim(seen, row):
    for key in ("request", "approval", "attempt", "result"):
        identity = ("register" if key in ("attempt", "result") else key, row[key])
        if identity in seen:
            raise ValueError
        seen.add(identity)


def bind(path, *, approval, attempt_id, now, profile=_SAMPLE):
    """Record once before handoff. Even an exact replay remains on hold."""
    try:
        row = _binding(approval, attempt_id, now, profile)
        with _ledger(path, write=True) as stream:
            _, seen = _rows(stream)
            _claim(seen, row)
            stream.write(_line(row))
        return "bound"
    except _ERRORS:
        return "held"


def recover_preview(path, *, approval=None, receipt=None, **inputs):
    """Reopen the original binding before delegating to the matching read-only preview."""
    try:
        with _ledger(path) as stream:
            rows, _ = _rows(stream)
        owner = _digest(approval.approval_id)
        row, = (r for r in rows if r["approval"] == owner)
        attempt = row["attempt"]
        profile = inputs.get("profile", _SAMPLE)
        if row != _binding(approval, attempt, inputs.get("now"), profile):
            raise ValueError
        # A reviewed profile changes the scope digest. Neither mode can fall
        # back to the other, even when the private approval and IDs coincide.
        verify = preview if profile is _SAMPLE else preview_register
        response = verify(Handoff(attempt, approval, receipt), **inputs)
        if response["status"] == "preview":
            # Recovery compares numbers by value. Preserve JSON types too, e.g.
            # a boolean must never stand in for the one-attempt ceiling.
            report = inputs["report"]
            if (type(report["max_attempts"]) is not int
                    or any(type(n) is not int for n in report["budget"].values())):
                raise ValueError
        return response
    except _ERRORS:
        pass
    return {"status": "withheld"}
