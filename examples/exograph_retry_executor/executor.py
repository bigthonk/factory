"""Run one authorized, serial trial against an explicitly trusted binary."""
from contextlib import nullcontext
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import stat
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic

from examples.proposal_roundtrip.roundtrip import PROJECT, Scope
from experiments.proposal_intake.__main__ import PREMISE
from experiments.proposal_intake.intake import Decision, Policy, check
from experiments.repeat_guard.guard import Proposal, Trial, assess
from providers.contract import strict_json

from .reader import (DESTINATION, REASON, SEED, checksum, parse_note, require,
                     snapshot, verify_read, verify_receipt, verify_sync)


RETRY = "exograph-0.2.0-refresh-v1"
READ_FIRST = "exograph-0.2.0-read-first-v1"
POLICIES = {RETRY: "refresh_checksum_then_retry_once", READ_FIRST: "read_before_retry"}


@dataclass(frozen=True)
class Approval:
    policy: Policy
    executor_id: str


@dataclass
class Diagnostic:
    last_confirmed: str = "attempt_charged"
    may_have_executed: bool = False


class Local:
    def __init__(self, binary, home, deadline, diagnostic):
        self.binary = binary
        self.home = home
        self.deadline = deadline
        self.diagnostic = diagnostic

    def remaining(self):
        seconds = self.deadline - monotonic()
        if seconds <= 0:
            raise TimeoutError
        return seconds

    def command(self, *args, discard=False, decision_append=False):
        timeout = self.remaining()
        if decision_append:
            # From the launch boundary on, even a lost reply can hide a write.
            self.diagnostic.may_have_executed = True
        result = subprocess.run(
            [self.binary, *args], cwd=self.home,
            env={"HOME": str(self.home), "TMPDIR": str(self.home)},
            stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL if discard else subprocess.PIPE,
            timeout=timeout, check=True)
        self.remaining()
        return result.stdout

    def call(self, tool, *, discard=False, decision_append=False, **arguments):
        data = self.command("call", "--root", "store", "--as", "person:tester",
                            tool, json.dumps(dict(DESTINATION, **arguments)),
                            discard=discard, decision_append=decision_append)
        if not discard:
            return strict_json(data.decode())

    def append(self, text, **options):
        observation = dict(category="decision", text=text, provenance="stated", unsourced=REASON)
        return self.call("note_append", observations=[observation],
                         decision_append=text != SEED, **options)


def _execute(local, identity, executor, evidence):
    progress = local.diagnostic
    require(local.command("--version").strip() == b"exograph 0.2.0")
    progress.last_confirmed = "version_checked"
    local.command("init", "--root", "store", "--name", "tester", "--org", "quill",
                  "--no-clients", discard=True)
    progress.last_confirmed = "initialized"
    seed = local.append(SEED, title="Retry")
    _, initial = snapshot(local.home, identity)
    require(len(initial) == 1)
    evidence["seed"] = dict(initial[0], line_id=verify_receipt(seed, initial[0]))
    progress.last_confirmed = "seed_verified"

    local.append(identity, expected_checksum=seed["checksum"], discard=True)
    progress.last_confirmed = "append_returned"
    text, first = snapshot(local.home, identity)
    require(len(first) == 2 and first[:1] == initial)
    evidence["writes"] = first[1:]
    progress.last_confirmed = "append_verified"
    refresh = local.call("read")
    verify_read(refresh, text)
    progress.last_confirmed = "refresh_verified"

    # The observer checks the first save in both arms. Only the control
    # uses the returned decision to suppress the second append.
    if executor == READ_FIRST:
        require(refresh["text"].splitlines()[-1] == first[1]["line"])
        evidence["retry"] = "already_present"
    else:
        receipt = local.append(identity, expected_checksum=refresh["loc"]["checksum"])
        evidence["retry"] = "submitted"
        progress.last_confirmed = "retry_returned"

    before = snapshot(local.home, identity)
    _, writes = before
    require(writes[:2] == first)
    evidence["writes"] = writes[1:]
    if executor == READ_FIRST:
        require(len(writes) == 2)
    else:
        evidence["retry_line_id"] = verify_receipt(receipt, writes[-1])
    progress.last_confirmed = "pre_rebuild_verified"

    # The one-shot calls leave this fresh root unindexed on 0.2.0.
    index = local.home / "store/index"
    require(not index.exists())
    sync = strict_json(local.command("sync", "--root", "store", "--no-fetch").decode())
    require(index.is_dir())
    verify_sync(sync, len(writes))
    progress.last_confirmed = "sync_verified"
    rebuilt = local.call("read")
    after = snapshot(local.home, identity)
    require(before == after)
    verify_read(rebuilt, after[0])
    local.remaining()
    progress.last_confirmed = "rebuild_verified"
    evidence["rebuilt_checksum"] = rebuilt["loc"]["checksum"]
    return after


def _authorize(offer, current, approval):
    if not isinstance(approval, Approval) or approval.executor_id not in (RETRY, READ_FIRST):
        return Decision("denied")
    return check(offer, policy=approval.policy, premise=PREMISE, current=current)


def _private_path(fixture):
    require(os.name == "posix" and isinstance(fixture, (str, Path)))
    path = Path(fixture)
    require(path.is_absolute())
    parent = path.parent.lstat()
    require(stat.S_ISDIR(parent.st_mode) and parent.st_uid == os.geteuid()
            and not parent.st_mode & 0o077)
    return path


def _completion(path, candidate, executor, text):
    # Bind the verified note to this trusted fixture and frozen inputs. This
    # detects incomplete writes or mix-ups, not forgery by the fixture owner.
    binding = [str(path), candidate.envelope, executor, [asdict(s) for s in PREMISE.sources]]
    digest = checksum(json.dumps(binding, sort_keys=True).encode() + b"\n" + text.encode())
    return (digest + "\n" + text).encode()


def _measurement(copies):
    observation = "single_save" if copies == 1 else "duplicate_save"
    return dict(status="measured", copies=copies, observation=observation)


def recover(offer, *, current, approval, fixture):
    """Recount a trusted, completed fixture without a binary or history writes."""
    decision = _authorize(offer, current, approval)
    if decision.status != "candidate":
        return {"status": decision.status}
    candidate = decision.candidate
    executor = approval.executor_id
    try:
        path = _private_path(fixture)
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                and not info.st_mode & 0o077 and info.st_nlink == 1)
        data = path.read_bytes()
        _, text = data.decode().split("\n", 1)
        require(data == _completion(path, candidate, executor, text))
        copies = len(parse_note(text, candidate.identity)) - 1
        require(copies == 1 or (executor == RETRY and copies == 2))
    except (OSError, ValueError):
        return {"status": "incomplete"}
    return dict(_measurement(copies), request_id=candidate.identity, executor_id=executor)


def run(offer, *, current, approval, history, binary, fixture=None):
    """The caller owns the authorization, trusted executable and complete history."""
    decision = _authorize(offer, current, approval)
    if decision.status != "candidate":
        return {"status": decision.status}
    candidate = decision.candidate
    executor = approval.executor_id
    revisions = {s.ref: s.revision for s in PREMISE.sources}
    proposal = Proposal(PROJECT, candidate.envelope, "duplicate-after-retry",
                        "model-1", executor, revisions)
    advice = assess(PROJECT, proposal, history)
    if advice.status != "new":
        return {"status": "review" if advice.status == "repeat" else advice.status}
    if not isinstance(history, list):
        return {"status": "review"}
    if not isinstance(binary, (str, Path)):
        return {"status": "invalid_binary"}
    binary = Path(binary)
    if not binary.is_absolute() or "\0" in str(binary) or not os.access(binary, os.X_OK):
        return {"status": "invalid_binary"}
    if not binary.is_file():
        return {"status": "invalid_binary"}

    evidence = dict(DESTINATION)
    scope = Scope("note_append", POLICIES[executor], executor, "physical_note_after_rebuild")
    result = dict(request_id=candidate.identity, executor_id=executor, scope=asdict(scope),
                  sources=[asdict(s) for s in PREMISE.sources], max_attempts=candidate.attempts,
                  budget=asdict(candidate.budget), evidence=evidence)
    completion = nullcontext()
    if fixture is not None:
        try:
            path = _private_path(fixture)
            completion = open(path, "xb", opener=lambda p, flags: os.open(p, flags, 0o600))
        except (OSError, ValueError):
            return {"status": "invalid_fixture"}
    diagnostic = Diagnostic()
    history.append(Trial(proposal, "pending"))
    deadline = monotonic() + candidate.budget.attempt_seconds
    try:
        with completion as stream, TemporaryDirectory() as home:
            local = Local(binary, Path(home), deadline, diagnostic)
            text, writes = _execute(local, candidate.identity, executor, evidence)
            if stream is not None:
                stream.write(_completion(path, candidate, executor, text))
                stream.flush()
        measured = _measurement(len(writes) - 1)
        rules = strict_json(candidate.envelope)["request"]["outcome_rules"]
        local.remaining()
    except (TimeoutError, subprocess.TimeoutExpired):
        reason = "timeout"
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
        reason = "incomplete_observation"
    else:
        history[-1] = Trial(proposal, rules[measured["observation"]])
        return dict(result, **measured)

    history[-1] = Trial(proposal, "outage")
    return dict(result, status="outage", reason=reason, diagnostic=asdict(diagnostic))
