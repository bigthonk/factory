"""One private, disposable South survey. No dispatcher or external instrument."""
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
from typing import Dict, FrozenSet, Tuple

from experiments.proposal_intake.gap import check_export
from experiments.proposal_intake.gap_demo import PREMISE, SOUTH, SURVEY
from experiments.proposal_intake.intake import Source
from providers.contract import is_count, strict_json


PIN = "60d4c09875ad4b94a6c6785f726617d90a2de7b066ab88f4cba1e16b4b3ad842"
HEADER = b"south-survey-v1\n"
LIMIT = 4096
INPUTS = (("east", "calibrated sounding line"), ("west", "calibrated sounding line"),
          ("tank", "unchanged"))


@dataclass(frozen=True)
class Approval:
    """Trusted human decision for one disposable run and its private reader."""
    request_id: str
    attempt_id: str
    recipient: str
    human_approved: bool
    disposable: bool
    max_attempts: int
    max_cost: int
    cost_unit: str
    expires_at: int


@dataclass(frozen=True)
class Access:
    """Independent grant and readable records at the trusted clock tick."""
    attempt_id: str
    recipient: str
    granted_projects: FrozenSet[str]
    readable: Tuple[Source, ...]
    observed_at: int
    expires_at: int


@dataclass
class Survey:
    """Lookup by run and actual input, with no knowledge of either prediction."""
    samples: Dict[Tuple[str, str], str]
    starts: int = field(default=0, init=False)

    def start(self):
        self.starts += 1
        if type(self.samples) is not dict or self.samples.keys() != set(INPUTS):
            return None
        return {run: self.samples[run, fixture] for run, fixture in INPUTS}


def _authorized(text, approval, access, now):
    if (not isinstance(approval, Approval) or not isinstance(access, Access)
            or approval.human_approved is not True or approval.disposable is not True
            or not isinstance(approval.attempt_id, str)
            or not re.fullmatch("[0-9a-f]{32}", approval.attempt_id)
            or not isinstance(approval.recipient, str) or not approval.recipient.strip()
            or len(approval.recipient) > 100
            or (access.recipient, access.attempt_id) != (approval.recipient, approval.attempt_id)
            or not all(is_count(n) for n in (now, access.observed_at, access.expires_at,
                                             approval.expires_at, approval.max_attempts,
                                             approval.max_cost))
            or access.observed_at != now or now >= min(approval.expires_at, access.expires_at)
            or approval.max_attempts != 1 or approval.max_cost != 2
            or not isinstance(text, str) or text != SOUTH
            or sha256(SOUTH.encode()).hexdigest() != PIN):
        return False
    report = check_export(text, executor=SURVEY, cost_unit=approval.cost_unit,
                          premise=PREMISE, current=access.readable,
                          granted_projects=access.granted_projects)
    return report.status == "compatible" and report.request_id == approval.request_id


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


def _append(stream, data):
    stream.write(data)
    stream.flush()
    os.fsync(stream.fileno())


def initialize(path):
    """Provision a new private ledger once. Never initialize during recovery."""
    with _ledger(path, create=True, write=True) as stream:
        _append(stream, HEADER)
    parent = os.open(Path(path).parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _complete(raw):
    return (type(raw) is dict and raw.keys() == {"east", "west", "tank"}
            and all(type(v) is str and v in ("pass", "fail") for v in raw.values()))


def _record(charge, raw):
    data = _canonical(raw).encode() + b"\n"
    digest = sha256(charge + data).hexdigest()
    return data + digest.encode() + b"\n", digest[:32]


def _report(approval, raw, ref):
    outcome = strict_json(SOUTH)["outcome_rules"].get(_canonical(raw))
    if outcome is None:
        return dict(status="open", result_ref=ref)
    result = dict(version=1, request_id=approval.request_id, attempt_id=approval.attempt_id,
                  result_refs=[ref], outcome=outcome,
                  limitations=["Synthetic South survey only. No operational clearance."])
    return dict(status="measured", result=result)


def _saved_evidence(charge, tail):
    """Require one complete original observation and its charge-bound digest."""
    try:
        raw = strict_json(tail.partition(b"\n")[0].decode())
    except ValueError:
        return None
    if _complete(raw):
        record, ref = _record(charge, raw)
        if tail == record:
            return raw, ref
    return None


def _replay(path, text, approval, current, now, *, operation, instrument=None,
            checkpoint=None, result_ref=None):
    if not _authorized(text, approval, current, now):
        return {"status": "withheld"}
    try:
        charge = _canonical(dict(approval=asdict(approval), attempts=1, units=2)).encode() + b"\n"
        if len(charge) > LIMIT // 2:  # Leave room for the header and complete evidence.
            return {"status": "incomplete"}
        with _ledger(path, write=operation == "execute") as stream:
            saved = stream.read(LIMIT + 1)
            if saved == HEADER and operation == "execute":
                if (not isinstance(instrument, Survey)
                        or (checkpoint is not None and not callable(checkpoint))):
                    return {"status": "incomplete"}
                # Commit the entire budget before crossing the instrument boundary.
                _append(stream, charge)
                if checkpoint is not None:
                    checkpoint("after_charge")
                raw = instrument.start()
                if checkpoint is not None:
                    checkpoint("after_report")
                if not _complete(raw):
                    return {"status": "incomplete"}
                record, ref = _record(charge, raw)
                _append(stream, record)
                if checkpoint is not None:
                    checkpoint("after_persist")
            else:
                if not saved.startswith(HEADER + charge):
                    return {"status": "withheld"}
                if len(saved) > LIMIT:
                    if operation != "recover":
                        return {"status": "withheld"}
                    evidence = None
                else:
                    evidence = _saved_evidence(charge, saved[len(HEADER + charge):])
                if evidence is None:
                    if operation == "recover":
                        return dict(status="unresolved", request_id=approval.request_id,
                                    attempt_id=approval.attempt_id)
                    return {"status": "incomplete"}
                raw, ref = evidence
            report = _report(approval, raw, ref)
            if operation == "resolve":
                if result_ref != ref:
                    return {"status": "incomplete"}
                report["observation"] = raw
            return report
    except (OSError, TypeError, ValueError, RecursionError):
        return {"status": "incomplete"}


def execute(path, text, *, instrument, approval=None, current=None, now=None, checkpoint=None):
    """Run once or return the saved report after a fresh access check.

    An optional trusted test hook receives each first-run boundary.
    """
    return _replay(path, text, approval, current, now, operation="execute",
                   instrument=instrument, checkpoint=checkpoint)


def recover(path, text, *, approval=None, current=None, now=None):
    """Read a charged attempt without a reply, reference or launch capability."""
    return _replay(path, text, approval, current, now, operation="recover")


def resolve(path, result_ref, *, approval=None, current=None, now=None):
    """Recheck access and the saved binding before returning the raw object."""
    return _replay(path, SOUTH, approval, current, now, operation="resolve",
                   result_ref=result_ref)
