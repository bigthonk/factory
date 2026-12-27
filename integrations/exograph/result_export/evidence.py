"""Private, local evidence for the published synthetic refresh-and-retry trial."""
from dataclasses import asdict
import json
import os
from pathlib import Path
import re
import stat

from examples.exograph_retry_executor import executor
from examples.exograph_retry_executor.reader import DESTINATION, checksum, parse_note, require
from examples.proposal_roundtrip.roundtrip import PROJECT, Scope
from experiments.proposal_intake.__main__ import OFFER, POLICY, PREMISE, SOURCES
from experiments.proposal_intake.intake import check
from experiments.proposal_intake.release import release
from experiments.repeat_guard.guard import Proposal
from providers.contract import strict_json


CANDIDATE = check(OFFER, policy=POLICY, premise=PREMISE, current=SOURCES).candidate
PROPOSAL = Proposal(PROJECT, CANDIDATE.envelope, "duplicate-after-retry", "model-1",
                    executor.RETRY, {s.ref: s.revision for s in SOURCES})
SCOPE = Scope("note_append", "refresh_checksum_then_retry_once", executor.RETRY,
              "physical_note_after_rebuild")
LIMIT = 32768
INVALID = (AttributeError, IndexError, KeyError, OSError, TypeError, ValueError, RecursionError)


def _encode(value):
    # Exact JSON comparisons also distinguish booleans from counts.
    return json.dumps(value, allow_nan=False, sort_keys=True).encode() + b"\n"


def _admitted(approval, result, current, now):
    try:
        decision = release(result, approval=approval, current=current, now=now)
        return (decision["status"] == "released" and approval.premise == PREMISE
                and approval.proposal == PROPOSAL)
    except INVALID:
        return False


def _path(directory, attempt, ref):
    require(os.name == "posix" and attempt != ref
            and all(re.fullmatch("[0-9a-f]{32}", key) for key in (attempt, ref)))
    root = Path(directory)
    info = root.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
            and not info.st_mode & 0o077)
    return root / (ref + ".json")


def _verify(bundle, attempt, ref):
    """Recount complete lines and reconstruct the exact allowed export and v1 result."""
    request = strict_json(OFFER)["request"]
    before, retry, rebuild = bundle["before_retry"], bundle["retry"], bundle["rebuild"]
    writes = [before["seed"], before["first"], *retry["additional_writes"]]
    note = rebuild["header"] + "".join(row["line"] + "\n" for row in writes)
    parsed = parse_note(note, request["id"])
    require(len(parsed) == len(writes) and len(writes) in (2, 3))

    verified = []
    previous = None
    for row, (line, _, digest, number) in zip(writes, parsed):
        key = row["write_id"]
        require(re.fullmatch(r"[0-9a-f]{12}\.[1-9][0-9]*", key))
        verified.append(dict(write_id=key, line=line, number=number, before=previous, after=digest))
        previous = digest
    require(len({row["write_id"] for row in verified}) == len(verified))
    for line_id in (before["seed"]["line_id"], retry["line_id"]):
        require(re.fullmatch("[0-9a-f]{12}", line_id))
    verified[0]["line_id"] = before["seed"]["line_id"]

    expected = dict(
        request=request, attempt_id=attempt, result_ref=ref, scope=asdict(SCOPE),
        budget=asdict(CANDIDATE.budget), sources=[asdict(s) for s in SOURCES],
        target=DESTINATION, before_retry=dict(seed=verified[0], first=verified[1]),
        retry=dict(action="submitted", line_id=retry["line_id"], additional_writes=verified[2:]),
        rebuild=dict(header=rebuild["header"], checksum=previous))
    require(_encode(bundle) == _encode(expected))
    copies = len(parsed) - 1
    observation = "duplicate_save" if copies == 2 else "single_save"
    result = dict(version=1, request_id=request["id"], attempt_id=attempt, result_refs=[ref],
                  outcome=request["outcome_rules"][observation],
                  limitations=["Synthetic local note and discarded reply only."])
    return dict(status="verified", result=result, counts=[1, copies, copies],
                observation=observation, write_ids=[row["write_id"] for row in verified[1:]])


def export(directory, *, attempt_id, report, fixture, approval, result, current, now):
    """At the trusted completion boundary, retain only a verified synthetic trial."""
    if not _admitted(approval, result, current, now):
        return {"status": "withheld"}
    try:
        ref = approval.result_ref
        path = _path(directory, attempt_id, ref)
        recovered = executor.recover(OFFER, current=current.readable, fixture=fixture,
                                     approval=executor.Approval(approval.policy, executor.RETRY))
        require(recovered["status"] == report["status"] == "measured")
        require(all(_encode(report[k]) == _encode(v) for k, v in recovered.items()))
        require(type(report["max_attempts"]) is int and report["max_attempts"] == 1)
        evidence = report["evidence"]
        first, *additional = evidence["writes"]
        _, note = Path(fixture).read_bytes().split(b"\n", 1)
        require(checksum(note) == evidence["rebuilt_checksum"])
        header = note.decode().split(evidence["seed"]["line"], 1)[0]
        bundle = dict(
            request=strict_json(OFFER)["request"], attempt_id=attempt_id, result_ref=ref,
            scope=report["scope"], budget=report["budget"], sources=report["sources"],
            target={k: evidence[k] for k in DESTINATION},
            before_retry=dict(seed=evidence["seed"], first=first),
            retry=dict(action=evidence["retry"], line_id=evidence["retry_line_id"],
                       additional_writes=additional),
            rebuild=dict(header=header, checksum=evidence["rebuilt_checksum"]))
        verified = _verify(bundle, attempt_id, ref)
        require(verified["observation"] == report["observation"]
                and verified["result"]["outcome"] == result.trial.outcome)
        data = _encode(bundle)
        require(len(data) <= LIMIT)
        with open(path, "xb", opener=lambda p, flags: os.open(p, flags, 0o600)) as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        return dict(status="exported", result=verified["result"], digest=checksum(data))
    except INVALID:
        return {"status": "incomplete"}


def read_back(directory, receipt):
    """Owner-side offline verification against the independently retained receipt."""
    try:
        result = receipt["result"]
        attempt = result["attempt_id"]
        ref, = result["result_refs"]
        path = _path(directory, attempt, ref)
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                and info.st_nlink == 1 and not info.st_mode & 0o077 and info.st_size <= LIMIT)
        data = path.read_bytes()
        require(checksum(data) == receipt["digest"] and receipt["status"] == "exported")
        verified = _verify(strict_json(data.decode()), attempt, ref)
        require(_encode(result) == _encode(verified["result"]))
        return verified
    except INVALID:
        return {"status": "incomplete"}


def resolve(directory, receipt, *, attempt_id, approval, result, current, now):
    """Recheck the private reservation and release at each dispatcher lookup."""
    if not _admitted(approval, result, current, now):
        return {"status": "withheld"}
    try:
        row = receipt["result"]
        require(row["attempt_id"] == attempt_id and row["result_refs"] == [approval.result_ref]
                and row["outcome"] == result.trial.outcome)
    except INVALID:
        return {"status": "incomplete"}
    return read_back(directory, receipt)
