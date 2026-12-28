"""Private offline handoff for one completed, synthetic South survey."""
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat

from experiments.direct_replay import adapter
from providers.contract import strict_json


LIMIT = 4096
LIMITATION = "Synthetic South survey only. No operational clearance."
INVALID = (KeyError, OSError, TypeError, ValueError, RecursionError)


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _line(value):
    return (_canonical(value) + "\n").encode()


def _require(condition):
    if not condition:
        raise ValueError


def _reconstruct(text, approval, ref, raw):
    """Reproduce the public adapter's reference and apply the whole observation key."""
    _require(type(raw) is dict and raw.keys() == {"east", "west", "tank"}
             and all(type(value) is str and value in ("pass", "fail") for value in raw.values()))
    charge = _line(dict(approval=asdict(approval), attempts=1, units=2))
    _require(sha256(charge + _line(raw)).hexdigest()[:32] == ref)

    scope = dict(human_approved=approval.human_approved, disposable=approval.disposable,
                 max_attempts=approval.max_attempts, max_cost=approval.max_cost,
                 cost_unit=approval.cost_unit, expires_at=approval.expires_at)
    artifact = dict(version=1, request_sha256=adapter.PIN, request_id=approval.request_id,
                    attempt_id=approval.attempt_id, result_ref=ref, scope=scope,
                    inputs=dict(adapter.INPUTS), observation=raw, limitations=[LIMITATION])
    outcome = strict_json(text)["outcome_rules"].get(_canonical(raw))
    if outcome is None:
        report = dict(status="open", result_ref=ref, observation=raw)
    else:
        result = dict(version=1, request_id=approval.request_id, attempt_id=approval.attempt_id,
                      result_refs=[ref], outcome=outcome, limitations=[LIMITATION])
        report = dict(status="measured", result=result, observation=raw)
    return _line(artifact), report


def _path(directory, ref):
    _require(isinstance(ref, str) and re.fullmatch("[0-9a-f]{32}", ref))
    root = Path(directory)
    info = root.lstat()
    _require(root.is_absolute() and stat.S_ISDIR(info.st_mode)
             and info.st_uid == os.geteuid() and not info.st_mode & 0o077)
    return root / (ref + ".json")


def _approval_digest(approval):
    return sha256(_line(asdict(approval))).hexdigest()


def _receipt(approval, ref, data):
    return dict(status="exported", result_ref=ref, sha256=sha256(data).hexdigest(),
                approval_sha256=_approval_digest(approval))


def export(ledger, directory, text, result_ref, *, approval=None, current=None, now=None):
    """Resolve an existing reference read-only. Return the receipt separately."""
    if not adapter._authorized(text, approval, current, now):
        return {"status": "withheld"}
    report = adapter.resolve(ledger, result_ref, approval=approval, current=current, now=now)
    if report["status"] not in ("measured", "open"):
        return report
    try:
        data, expected = _reconstruct(text, approval, result_ref, report["observation"])
        _require(expected == report and len(data) <= LIMIT)
        path = _path(directory, result_ref)
        with open(path, "xb", opener=lambda p, flags: os.open(p, flags, 0o600)) as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        # The receipt may outlive the producer's only copy.
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
        return _receipt(approval, result_ref, data)
    except INVALID:
        return {"status": "incomplete"}


def verify(directory, text, receipt, *, approval=None, current=None, now=None):
    """Recheck present authority and original approval before opening any evidence."""
    if not adapter._authorized(text, approval, current, now):
        return {"status": "withheld"}
    try:
        if receipt["approval_sha256"] != _approval_digest(approval):
            return {"status": "withheld"}
        ref = receipt["result_ref"]
        path = _path(directory, ref)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                     and info.st_nlink == 1 and not info.st_mode & 0o077)
            data = stream.read(LIMIT + 1)
        _require(len(data) <= LIMIT and receipt == _receipt(approval, ref, data))
        raw = strict_json(data.decode())["observation"]
        expected, report = _reconstruct(text, approval, ref, raw)
        _require(data == expected)
        return report
    except INVALID:
        return {"status": "incomplete"}
