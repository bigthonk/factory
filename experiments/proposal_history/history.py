"""Private, single-host history for the published Quill file experiment."""
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from typing import Optional

from examples.proposal_roundtrip import roundtrip
from experiments.proposal_intake.intake import Premise, Source, check
from experiments.repeat_guard.guard import Proposal, Trial, assess
from providers.contract import strict_json


_HEADER = b"quill-file-history-v1\n"
_ERRORS = (AttributeError, KeyError, OSError, RecursionError, TypeError, ValueError)


@contextmanager
def _locked(path, *, create=False):
    path = Path(path)
    parent = path.parent.lstat()
    if (not path.is_absolute() or not stat.S_ISDIR(parent.st_mode)
            or parent.st_uid != os.geteuid() or parent.st_mode & 0o077):
        raise ValueError("expected an owner-only directory")
    flags = os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
    if create:
        flags |= os.O_CREAT | os.O_EXCL
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "a+b") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600):
            raise ValueError("expected a private regular file")
        fcntl.flock(fd, fcntl.LOCK_EX)
        stream.seek(0)
        yield stream


def _write(stream, data):
    stream.write(data)
    stream.flush()
    os.fsync(stream.fileno())


def initialize(path):
    """Provision a known-empty history once. Never call as restart recovery."""
    with _locked(path, create=True) as stream:
        _write(stream, _HEADER)
    parent = os.open(Path(path).parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


def _line(event):
    data = json.dumps(event, sort_keys=True, allow_nan=False).encode()
    return sha256(data).hexdigest().encode() + b" " + data + b"\n"


def _proposal(candidate, premise):
    refs = strict_json(candidate.envelope)["request"]["evidence_refs"]
    revisions = {s.ref: s.revision for s in premise.sources if s.ref in refs}
    return Proposal(roundtrip.PROJECT, candidate.envelope, "duplicate-after-retry",
                    "model-1", roundtrip.FIXTURE.executor_id, revisions)


@dataclass(frozen=True)
class _Entry:
    premise: Premise
    trial: Trial
    artifact: Optional[dict] = None


def _complete(entry, artifact, policy):
    # Interpret the recording only in its original context. Never accept a
    # stored verdict, or use a historical snapshot to authorize a new offer.
    premise = entry.premise
    evidence = roundtrip.reuse(artifact, target=roundtrip.FILE_CREATE,
                               offer=premise.proposal, premise=premise,
                               current=premise.sources, policy=policy)
    if evidence["status"] != "reusable" or evidence["artifact"] != artifact:
        raise ValueError("unverified completion")
    return _Entry(premise, Trial(entry.trial.proposal, evidence["outcome"]),
                  evidence["artifact"])


def _restore(stream, policy):
    """Replay alternating claims and recordings, allowing one pending tail."""
    if stream.readline() != _HEADER:
        raise ValueError("unknown history")
    entries = []
    for line in stream:
        event = strict_json(line.partition(b" ")[2].decode())
        if line != _line(event):
            raise ValueError("damaged history")
        if entries and entries[-1].artifact is None:
            if set(event) != {"artifact"}:
                raise ValueError("expected completion")
            entries[-1] = _complete(entries[-1], event["artifact"], policy)
            continue

        raw = event["premise"]
        if set(raw) != {"proposal", "sources"} or not isinstance(raw["sources"], list):
            raise ValueError("invalid premise")
        premise = Premise(raw["proposal"], tuple(Source(**s) for s in raw["sources"]))
        candidate = check(premise.proposal, premise=premise, current=premise.sources,
                          policy=policy).candidate
        if candidate is None or event != dict(premise=raw, candidate=candidate.envelope):
            raise ValueError("invalid claim")
        proposal = _proposal(candidate, premise)
        advice = assess(roundtrip.PROJECT, proposal, [e.trial for e in entries])
        if (advice.status not in ("new", "repeat")
                or any(not _same_scope(e.premise, premise) for e in entries)):
            raise ValueError("inconsistent trial history")
        entries.append(_Entry(premise, Trial(proposal, "pending")))
    return entries


def _same_scope(original, premise):
    # The guard compares revision labels for evidence only. A ref moving
    # projects or a decision revision changing needs separate review.
    decisions = strict_json(original.proposal)["request"]["decision_refs"]

    def bindings(snapshot):
        return {s.ref: (s.project, s.revision if s.ref in decisions else None)
                for s in snapshot.sources}

    return bindings(original) == bindings(premise)


def _intake(offer, premise, current, policy):
    decision = check(offer, premise=premise, current=current, policy=policy)
    if decision.status != "candidate":
        return None, decision.status
    if roundtrip.PROJECT not in policy.granted_projects:
        return None, "denied"
    return decision.candidate, None


def run(path, offer, *, premise, current, policy, approval=None):
    """Commission only with a separate, exact approved Premise for this offer."""
    recording = None
    try:
        candidate, withheld = _intake(offer, premise, current, policy)
        if withheld:
            return {"status": withheld}
        proposal = _proposal(candidate, premise)
        with _locked(path) as stream:
            entries = _restore(stream, policy)
            if any(not _same_scope(e.premise, premise) for e in entries):
                return {"status": "review"}
            history = [e.trial for e in entries]
            advice = assess(roundtrip.PROJECT, proposal, history)
            if advice.status not in ("new", "repeat"):
                return {"status": advice.status}
            if not isinstance(approval, Premise) or approval != premise:
                return {"status": "approval_required"}

            # Keep the lock through execution. The serial example receives
            # the pre-claim snapshot and records the same claim in memory.
            _write(stream, _line(dict(premise=asdict(premise), candidate=candidate.envelope)))
            report = roundtrip.run(offer, premise=premise, current=current, policy=policy,
                                   executor=roundtrip.FIXTURE, history=history)
            if report["status"] != "measured":
                return {"status": report["status"]}
            entry = _Entry(premise, Trial(proposal, "pending"))
            completed = _complete(entry, report["artifact"], policy)
            if history != [e.trial for e in entries] + [completed.trial]:
                raise ValueError("executor history mismatch")
            recording = completed.artifact
            _write(stream, _line(dict(artifact=recording)))
            return report
    except _ERRORS:
        # The fixture has discarded its temporary file. Preserve the only
        # copy for reconciliation even if append, sync or close failed.
        if recording is not None:
            return {"status": "review", "recording": recording}
        return {"status": "review"}


def recover(path, *, premise, current, policy, recording=None):
    """Read one exact trial or reconcile it with a trusted recovered recording."""
    try:
        _, withheld = _intake(premise.proposal, premise, current, policy)
        if withheld:
            return {"status": withheld}
        with _locked(path) as stream:
            entries = _restore(stream, policy)
            entry, = (e for e in entries if e.premise == premise)
            if recording is not None:
                if entry.artifact is not None:
                    return {"status": "review"}
                entry = _complete(entry, recording, policy)
                _write(stream, _line(dict(artifact=entry.artifact)))
            if entry.artifact is None:
                return {"status": "pending"}
            # A previous sync error may have left a readable completion.
            if recording is None:
                os.fsync(stream.fileno())
            return dict(status="verified", trial=entry.trial, artifact=entry.artifact)
    except _ERRORS:
        return {"status": "review"}
