"""Run one authorized, serial trial against an explicitly trusted binary."""
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic

from examples.proposal_roundtrip.roundtrip import PROJECT, Scope
from experiments.proposal_intake.__main__ import PREMISE
from experiments.proposal_intake.intake import Policy, check
from experiments.repeat_guard.guard import Proposal, Trial, assess
from providers.contract import strict_json

from .reader import (DESTINATION, REASON, SEED, require, snapshot, verify_read,
                     verify_receipt, verify_sync)


RETRY = "exograph-0.2.0-refresh-v1"
READ_FIRST = "exograph-0.2.0-read-first-v1"
POLICIES = {RETRY: "refresh_checksum_then_retry_once", READ_FIRST: "read_before_retry"}


@dataclass(frozen=True)
class Approval:
    policy: Policy
    executor_id: str


class Local:
    def __init__(self, binary, home, deadline):
        self.binary = binary
        self.home = home
        self.deadline = deadline

    def remaining(self):
        seconds = self.deadline - monotonic()
        if seconds <= 0:
            raise TimeoutError
        return seconds

    def command(self, *args, discard=False):
        result = subprocess.run(
            [self.binary, *args], cwd=self.home,
            env={"HOME": str(self.home), "TMPDIR": str(self.home)},
            stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL if discard else subprocess.PIPE,
            timeout=self.remaining(), check=True)
        self.remaining()
        return result.stdout

    def call(self, tool, *, discard=False, **arguments):
        data = self.command("call", "--root", "store", "--as", "person:tester",
                            tool, json.dumps(dict(DESTINATION, **arguments)), discard=discard)
        if not discard:
            return strict_json(data.decode())

    def append(self, text, **options):
        observation = dict(category="decision", text=text, provenance="stated", unsourced=REASON)
        return self.call("note_append", observations=[observation], **options)


def _execute(local, identity, executor, evidence):
    require(local.command("--version").strip() == b"exograph 0.2.0")
    local.command("init", "--root", "store", "--name", "tester", "--org", "quill",
                  "--no-clients", discard=True)
    seed = local.append(SEED, title="Retry")
    _, initial = snapshot(local.home, identity)
    require(len(initial) == 1)
    evidence["seed"] = dict(initial[0], line_id=verify_receipt(seed, initial[0]))

    local.append(identity, expected_checksum=seed["checksum"], discard=True)
    text, first = snapshot(local.home, identity)
    require(len(first) == 2 and first[:1] == initial)
    evidence["writes"] = first[1:]
    refresh = local.call("read")
    verify_read(refresh, text)

    # The observer checks the first save in both arms. Only the control
    # uses the returned decision to suppress the second append.
    if executor == READ_FIRST:
        require(refresh["text"].splitlines()[-1] == first[1]["line"])
        evidence["retry"] = "already_present"
    else:
        evidence["retry"] = "submitted"
        receipt = local.append(identity, expected_checksum=refresh["loc"]["checksum"])

    before = snapshot(local.home, identity)
    _, writes = before
    require(writes[:2] == first)
    evidence["writes"] = writes[1:]
    if executor == READ_FIRST:
        require(len(writes) == 2)
    else:
        evidence["retry_line_id"] = verify_receipt(receipt, writes[-1])

    # The one-shot calls leave this fresh root unindexed on 0.2.0.
    index = local.home / "store/index"
    require(not index.exists())
    sync = strict_json(local.command("sync", "--root", "store", "--no-fetch").decode())
    require(index.is_dir())
    verify_sync(sync, len(writes))
    rebuilt = local.call("read")
    after = snapshot(local.home, identity)
    require(before == after)
    verify_read(rebuilt, after[0])
    evidence["rebuilt_checksum"] = rebuilt["loc"]["checksum"]
    return len(after[1]) - 1  # Exclude setup.


def run(offer, *, current, approval, history, binary):
    """The caller owns the authorization, trusted executable and complete history."""
    if not isinstance(approval, Approval) or approval.executor_id not in (RETRY, READ_FIRST):
        return {"status": "denied"}
    decision = check(offer, policy=approval.policy, premise=PREMISE, current=current)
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
    history.append(Trial(proposal, "pending"))
    deadline = monotonic() + candidate.budget.attempt_seconds
    try:
        with TemporaryDirectory() as home:
            local = Local(binary, Path(home), deadline)
            copies = _execute(local, candidate.identity, executor, evidence)
        local.remaining()
    except (TimeoutError, subprocess.TimeoutExpired):
        reason = "timeout"
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
        reason = "incomplete_observation"
    else:
        observation = "single_save" if copies == 1 else "duplicate_save"
        rules = strict_json(candidate.envelope)["request"]["outcome_rules"]
        history[-1] = Trial(proposal, rules[observation])
        return dict(result, status="measured", copies=copies, observation=observation)

    history[-1] = Trial(proposal, "outage")
    return dict(result, status="outage", reason=reason)
