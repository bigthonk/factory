"""Schedule the frozen note retry with one serial, disposable dispatcher."""
from dataclasses import dataclass
import os
from pathlib import Path

from examples.exograph_retry_executor import executor
from examples.proposal_roundtrip.roundtrip import Capabilities, PROJECT
from experiments.proposal_intake.__main__ import PREMISE
from experiments.proposal_intake.intake import check as intake
from experiments.repeat_guard.guard import Proposal, Trial, assess
from providers.contract import strict_json
from scheduling.exploration.compatibility.__main__ import ROUTE
from scheduling.exploration.compatibility.preflight import check
from scheduling.exploration.scheduler import Investigation


# The entire refresh-and-retry protocol, independently of the incoming offer.
PROFILE = Capabilities(executor.RETRY, "retry_after_ack_loss", True, 1, 60, 2)


def _plan(candidate, remaining):
    """Compare this profile to every balance reported by the simulator preflight."""
    request = strict_json(candidate.envelope)["request"]
    limits = candidate.budget
    if (request["test_id"] != PROFILE.test_id or not PROFILE.accepts_original_id
            or candidate.attempts != PROFILE.attempts or limits.spend_cents
            or limits.attempt_seconds != PROFILE.seconds
            or limits.attempt_tokens != PROFILE.tokens):
        return dict(status="incompatible", reason="profile_mismatch")

    needs = {
        "attempts": PROFILE.attempts,
        "request_seconds": PROFILE.seconds,
        "policy_seconds": PROFILE.seconds,
        "allocation_seconds": PROFILE.seconds,
        "grant_seconds": PROFILE.seconds,
        "request_tokens": PROFILE.tokens,
        "allocation_tokens": PROFILE.tokens,
        "grant_tokens": PROFILE.tokens,
        "per_attempt_tokens": PROFILE.tokens,
        "workers": 1,
    }
    if needs.keys() != remaining.keys():
        return dict(status="incomplete", reason="unknown_limits")
    shortfalls = [name for name, need in needs.items() if need > remaining[name]]
    return dict(status="incompatible" if shortfalls else "compatible",
                executor_id=PROFILE.executor_id, steps=PROFILE.attempts,
                seconds=PROFILE.seconds, peak_tokens=PROFILE.tokens, shortfalls=shortfalls)


@dataclass
class _NoteTrial(Investigation):
    """Settle the observed result instead of performing a simulated set insertion."""
    terminal: str = "outage"

    def step(self):
        self.attempts += 1
        self.tokens += PROFILE.tokens
        self.outcome = self.terminal


def schedule(trial, budget_json, offer, *, current, approval, history, binary):
    """Use the scheduler's original budget and exclusive ownership through settlement."""
    if (not isinstance(approval, executor.Approval)
            or approval.executor_id != PROFILE.executor_id):
        return dict(status="denied")
    decision = intake(offer, policy=approval.policy, premise=PREMISE, current=current)
    if decision.status != "candidate":
        return dict(status=decision.status)
    candidate = decision.candidate
    proposal = Proposal(PROJECT, candidate.envelope, "duplicate-after-retry", "model-1",
                        PROFILE.executor_id, {s.ref: s.revision for s in PREMISE.sources})
    advice = assess(PROJECT, proposal, history)
    if advice.status != "new" or not isinstance(history, list):
        return dict(status="equivalent" if advice.status == "equivalent" else "review")
    if trial.active or candidate.identity in trial.jobs:
        return dict(status="review")

    # #284 probes only its own deterministic simulator. Reuse its checked
    # balances, never its step counts or outcome, for the other executor.
    simulator = check(trial, ROUTE, candidate.envelope,
                      policy=approval.policy, budget_json=budget_json)
    if simulator["status"] not in ("compatible", "incompatible"):
        return simulator
    plan = _plan(candidate, simulator["remaining"])
    report = dict(simulator=simulator, plan=plan)
    if plan["status"] != "compatible":
        return dict(report, status=plan["status"])
    if (not isinstance(binary, (str, Path)) or not Path(binary).is_absolute()
            or "\0" in str(binary) or not os.access(binary, os.X_OK)
            or not Path(binary).is_file()):
        return dict(report, status="invalid_binary")

    # claim reuses an existing job for this exact route and envelope. Install
    # only under exclusive dispatch and keep no job on a capacity veto.
    job = _NoteTrial(ROUTE, candidate)
    trial.jobs[candidate.identity] = job
    claim = trial.claim(trial.now, *ROUTE, candidate.envelope)
    if claim != "started":
        del trial.jobs[candidate.identity]
        return dict(report, status="deferred", reason=claim)

    previous = len(history)
    try:
        result = executor.run(offer, current=current, approval=approval,
                              history=history, binary=binary)
        if result["status"] == "measured":
            job.terminal = history[-1].outcome
            report.update(copies=result["copies"], observation=result["observation"])
    finally:
        # Even an interrupted handoff or a vanished executable consumes the
        # started attempt. Never leave a fresh retry available on that history.
        if len(history) == previous:
            history.append(Trial(proposal, "outage"))
        elif history[-1].outcome == "pending":
            history[-1] = Trial(proposal, "outage")
        trial.begin(trial.now + 1, None, ())
    return dict(report, status="outage" if job.terminal == "outage" else "measured",
                attempt=trial.history[-1].copy())
