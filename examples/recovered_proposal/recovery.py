"""Reconcile a private executor outage in the caller's complete trial history."""
from dataclasses import asdict, dataclass
import json
from pathlib import Path

from examples.exograph_retry_executor.executor import Approval, POLICIES, recover
from examples.exograph_retry_executor.reader import DESTINATION, checksum
from examples.proposal_roundtrip.roundtrip import PROJECT, Scope
from experiments.proposal_intake.__main__ import PREMISE
from experiments.proposal_intake.intake import check
from experiments.proposal_intake.release import Approval as ReleaseApproval, Result, release
from experiments.repeat_guard.guard import Proposal, Trial, assess
from providers.contract import strict_json


def receipt_for(approval, fixture, report):
    """Take this fingerprint once at the trusted run boundary, before handoff."""
    policy = approval.policy
    binding = [approval.executor_id, policy.exploration, sorted(policy.granted_projects),
               sorted(policy.approved_tests), policy.max_minutes, str(fixture), report]
    return checksum(json.dumps(binding, sort_keys=True, allow_nan=False).encode())


def _verified_rebuild(report, candidate, executor):
    scope = Scope("note_append", POLICIES[executor], executor, "physical_note_after_rebuild")
    return (report["status"] == "outage"
            and report["request_id"] == candidate.identity
            and report["executor_id"] == executor
            and report["scope"] == asdict(scope)
            and report["sources"] == [asdict(s) for s in PREMISE.sources]
            and report["max_attempts"] == candidate.attempts
            and report["budget"] == asdict(candidate.budget)
            and report["diagnostic"]["last_confirmed"] == "rebuild_verified"
            and report["diagnostic"]["may_have_executed"] is True
            and all(report["evidence"][k] == v for k, v in DESTINATION.items()))


def _reconcile(offer, *, current, approval, fixture, report, receipt, history):
    if not isinstance(approval, Approval) or approval.executor_id not in tuple(POLICIES):
        return {"status": "denied"}
    decision = check(offer, policy=approval.policy, premise=PREMISE, current=current)
    if decision.status != "candidate":
        return {"status": decision.status}

    candidate = decision.candidate
    executor = approval.executor_id
    proposal = Proposal(PROJECT, candidate.envelope, "duplicate-after-retry", "model-1",
                        executor, {s.ref: s.revision for s in PREMISE.sources})
    if not isinstance(history, list) or Trial(proposal, "outage") not in history:
        return {"status": "review"}

    try:
        if (receipt != receipt_for(approval, fixture, report)
                or not _verified_rebuild(report, candidate, executor)):
            return {"status": "incomplete"}
        measured = recover(offer, current=current, approval=approval, fixture=fixture)
        if measured["status"] != "measured":
            return {"status": measured["status"]}
        # #283 validates the bound file and recounts it. Match those same note
        # bytes to the original rebuild, even if another valid fixture exists.
        _, note = Path(fixture).read_bytes().split(b"\n", 1)
        evidence = report["evidence"]
        copies = len(evidence["writes"])
        observation = {1: "single_save", 2: "duplicate_save"}[copies]
        if (checksum(note) != evidence["rebuilt_checksum"]
                or measured != dict(status="measured", request_id=candidate.identity,
                                    executor_id=executor, copies=copies, observation=observation)):
            return {"status": "incomplete"}
    except (KeyError, TypeError, ValueError, OSError, RecursionError):
        return {"status": "incomplete"}

    rules = strict_json(candidate.envelope)["request"]["outcome_rules"]
    completion = Trial(proposal, rules[observation])
    # Preserve the outage. The guard groups both rows by original request ID
    # and checks the entire snapshot for conflicts before we mutate it.
    advice = assess(PROJECT, proposal, history + [completion])
    if advice.status != "equivalent":
        return {"status": "review"}
    try:
        completion = history[history.index(completion)]
    except ValueError:
        history.append(completion)
    return dict(status=advice.status, trial=completion,
                copies=copies, observation=observation)


def reconcile(offer, *, current, approval, fixture, report, receipt, history):
    """Private dispatcher advice only. Never forward this to a recipient."""
    result = _reconcile(offer, current=current, approval=approval, fixture=fixture,
                        report=report, receipt=receipt, history=history)
    if "trial" in result:
        result["outcome"] = result.pop("trial").outcome
    return result


@dataclass(frozen=True)
class DeliveryReceipt:
    """Keep the pre-dispatch reservation with the private outage fingerprint."""
    original: ReleaseApproval
    fingerprint: str


def deliver(offer, *, current, approval, fixture, report, receipt, history,
            read_access=None, clock=None):
    """Reconcile privately, then return only the release policy's response."""
    if not isinstance(receipt, DeliveryReceipt):
        return release(None)
    recovered = _reconcile(offer, current=current, approval=approval, fixture=fixture,
                           report=report, receipt=receipt.fingerprint, history=history)
    original = receipt.original
    if ("trial" not in recovered or not isinstance(original, ReleaseApproval)
            or not callable(read_access) or not callable(clock)):
        return release(None)

    # Use the actual charged trial and the sources verified against the report.
    # No part of the result index comes from the requesting reader.
    record = Result(original.approval_id, original.result_ref, PREMISE.sources, recovered["trial"])
    try:
        access = read_access()
        now = clock()
    except Exception:
        # Neither callback has a fixed error type. Keep failure details private.
        return release(None)
    return release(record, approval=original, current=access, now=now)
