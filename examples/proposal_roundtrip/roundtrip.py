"""One trusted, serial dispatcher for the disposable retry experiment."""
from copy import deepcopy
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from experiments.proposal_intake.intake import Decision, check
from experiments.repeat_guard.guard import Proposal, Trial, assess
from providers.contract import is_count, strict_json
from scheduling.exploration.candidate import parse


PROJECT = "Quill"
EXECUTOR_ID = "exclusive-save-v1"
NOTE_SAMPLE_ID = "synthetic-note-append-v1"


@dataclass(frozen=True)
class Scope:
    operation: str
    retry_policy: str
    implementation_revision: str
    durability_boundary: str


# Local measurement profiles. Only the file control can be dispatched here.
FILE_CREATE = Scope("exclusive_file_create", "retry_same_create_once",
                    EXECUTOR_ID, "closed_file_readback")
NOTE_APPEND = Scope("note_append", "refresh_checksum_then_retry_once",
                    NOTE_SAMPLE_ID, "physical_note_readback")
PROFILES = {EXECUTOR_ID: FILE_CREATE, NOTE_SAMPLE_ID: NOTE_APPEND}


@dataclass(frozen=True)
class Capabilities:
    executor_id: str
    test_id: str
    accepts_original_id: bool
    attempts: int
    seconds: int
    tokens: int


FIXTURE = Capabilities(EXECUTOR_ID, "retry_after_ack_loss", True, 1, 60, 2)


def _intake(offer, premise, current, policy):
    decision = check(offer, premise=premise, current=current, policy=policy)
    if decision.status == "candidate" and PROJECT not in policy.granted_projects:
        return Decision("denied")
    return decision


def _compatible(executor, candidate, request):
    # Only this implementation and its known resource profile are registered.
    return (isinstance(executor, Capabilities) and executor == FIXTURE
            and executor.accepts_original_id is True
            and all(is_count(n, 1) for n in
                    (executor.attempts, executor.seconds, executor.tokens))
            and executor.test_id == request["test_id"]
            and executor.attempts <= candidate.attempts
            and executor.seconds <= candidate.budget.attempt_seconds
            and executor.tokens <= candidate.budget.attempt_tokens)


def _save(path, record):
    try:
        with path.open("xb") as stream:
            stream.write(record)
    except FileExistsError:
        return False
    return True


def _execute(proposal, executor, sources):
    candidate = parse(proposal.candidate)
    record = candidate.identity.encode("ascii") + b"\n"
    with TemporaryDirectory() as directory:
        path = Path(directory) / "decisions"
        _save(path, record)  # Discard the acknowledgement.
        retry_inserted = _save(path, record)
        stored = path.read_bytes()

    # An empty, partial or unrelated recording is not evidence of a single save.
    if stored not in (record, record * 2) or (retry_inserted and stored == record):
        return None
    return {
        "request_id": candidate.identity,
        "executor_id": executor.executor_id,
        "scope": asdict(FILE_CREATE),
        "sources": [asdict(source) for source in sources],
        "saved_ids": stored.decode("ascii").splitlines(),
    }


def _observation(artifact):
    return "single_save" if len(artifact["saved_ids"]) == 1 else "duplicate_save"


def reuse(artifact, *, offer, premise, current, policy, target=None):
    """Interpret a trusted local recording for one independently supplied target."""
    decision = _intake(offer, premise, current, policy)
    if decision.status != "candidate":
        return {"status": decision.status}

    candidate = decision.candidate
    if not isinstance(artifact, dict):
        return {"status": "incomplete", "reason": "missing_artifact"}
    if (artifact.get("request_id") != candidate.identity
            or artifact.get("sources") != [asdict(s) for s in premise.sources]):
        return {"status": "incompatible", "reason": "binding_mismatch"}
    if artifact.get("saved_ids") not in ([candidate.identity], [candidate.identity] * 2):
        return {"status": "incomplete", "reason": "invalid_recording"}

    # Snapshot the evidence. Never forward an old interpretation alongside it.
    fields = ("request_id", "sources", "saved_ids", "executor_id", "scope")
    recording = {key: deepcopy(artifact[key]) for key in fields if key in artifact}
    raw = {"artifact": recording, "observation": _observation(recording)}
    executor_id = artifact.get("executor_id")
    if not isinstance(executor_id, str) or executor_id not in PROFILES:
        return dict(raw, status="incompatible", reason="unknown_executor")
    expected = asdict(PROFILES[executor_id])
    measured = artifact.get("scope")
    if not isinstance(measured, dict) or not expected.keys() <= measured.keys():
        return dict(raw, status="incomplete", reason="missing_scope")
    if measured != expected:
        return dict(raw, status="incompatible", reason="executor_scope_mismatch")
    if not isinstance(target, Scope):
        return dict(raw, status="incomplete", reason="missing_target")
    for field in expected:
        value = getattr(target, field)
        if not isinstance(value, str) or not value.strip():
            return dict(raw, status="incomplete", reason="missing_" + field)
        if value != measured[field]:
            return dict(raw, status="incompatible", reason=field + "_mismatch")

    request = strict_json(candidate.envelope)["request"]
    return dict(raw, status="reusable", outcome=request["outcome_rules"][raw["observation"]])


def run(offer, *, premise, current, policy, executor, history):
    """Check fresh authority and update a trusted project history in place."""
    decision = _intake(offer, premise, current, policy)
    if decision.status != "candidate":
        return {"status": decision.status}

    candidate = decision.candidate
    request = strict_json(candidate.envelope)["request"]
    if not _compatible(executor, candidate, request):
        return {"status": "incompatible"}
    revisions = {s.ref: s.revision for s in premise.sources
                 if s.ref in request["evidence_refs"]}
    proposal = Proposal(PROJECT, candidate.envelope, "duplicate-after-retry",
                        "model-1", executor.executor_id, revisions)
    advice = assess(PROJECT, proposal, history)
    if advice.status not in ("new", "repeat"):
        return {"status": advice.status}
    if not isinstance(history, list):
        return {"status": "review"}

    history.append(Trial(proposal, "pending"))
    try:
        artifact = _execute(proposal, executor, premise.sources)
    except OSError:
        artifact = None
    result = {"request_id": candidate.identity, "executor_id": executor.executor_id,
              "max_attempts": candidate.attempts, "budget": asdict(candidate.budget)}
    if artifact is None:
        history[-1] = Trial(proposal, "outage")
        return dict(result, status="outage")

    # This disposition belongs only to the guard's fixed fixture revision.
    observation = _observation(artifact)
    history[-1] = Trial(proposal, request["outcome_rules"][observation])
    return dict(result, status="measured", artifact=artifact, observation=observation)
