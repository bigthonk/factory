"""One trusted, serial dispatcher for the disposable retry experiment."""
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from experiments.proposal_intake.intake import check
from experiments.repeat_guard.guard import Proposal, Trial, assess
from providers.contract import is_count, strict_json
from scheduling.exploration.candidate import parse


PROJECT = "Quill"
EXECUTOR_ID = "exclusive-save-v1"


@dataclass(frozen=True)
class Capabilities:
    executor_id: str
    test_id: str
    accepts_original_id: bool
    attempts: int
    seconds: int
    tokens: int


FIXTURE = Capabilities(EXECUTOR_ID, "retry_after_ack_loss", True, 1, 60, 2)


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
        "sources": [asdict(source) for source in sources],
        "saved_ids": stored.decode("ascii").splitlines(),
    }


def run(offer, *, premise, current, policy, executor, history):
    """Check fresh authority and update a trusted project history in place."""
    decision = check(offer, premise=premise, current=current, policy=policy)
    if decision.status != "candidate":
        return {"status": decision.status}
    if PROJECT not in policy.granted_projects:
        return {"status": "denied"}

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

    observation = "single_save" if len(artifact["saved_ids"]) == 1 else "duplicate_save"
    outcome = request["outcome_rules"][observation]
    history[-1] = Trial(proposal, outcome)
    return dict(result, status="measured", artifact=artifact,
                observation=observation, outcome=outcome)
