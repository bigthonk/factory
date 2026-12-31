"""Project private guarded observations onto the existing matched-pair scorer."""
from dataclasses import replace
import hashlib
import json
import uuid

from integrations.exograph.worker_read import recheck
from metrics.decision_gain import pair_from_requests, task_input_digest
from metrics.decision_gain.first_actions import DecisionKey, FirstAction, compare_first_actions
from workers.assignment_evidence import serialize

from .capture import capture
from .diagnostics import diagnose


RETENTION_CASES = ("missing_control", "contaminated", "unmatched", "missing_report")
CASES = ("unchanged", "corrected", "retry", "late", "revoked", "revoked_action",
         "stale", "no_action", "lost_response") + RETENTION_CASES


def _written(answer, expected):
    if answer is None:
        return None
    if answer == recheck.ABSTAIN:
        return "abstain"
    return "correct" if answer == expected else "incorrect"


def _choice(pool, citation):
    """Bind a pool to the entire evidence locator, including the source line."""
    if pool not in ("compact", "large"):
        return None
    for record, line in ((7, 2), (8, 3)):
        if citation == [recheck.QUERY.repository, recheck.QUERY.revision,
                        f"handoff:{record}", f"{recheck.TABLE}:{line}"]:
            return f"{pool}-{record}"
    # The queue accepts a batch even if the citation is null or malformed.
    return "wrong-citation"


def project(attempt, pair_id, revision):
    """Return a private first action and an allowlisted diagnostic for this run."""
    receipt = attempt.target
    audit = dict(deliveries=None, first=None, proof=None)
    if type(receipt) is not dict or not {"first", "deliveries"} <= receipt.keys():
        return None, audit
    count = receipt.get("deliveries")
    first = receipt.get("first")
    if type(count) is not int or count < 0 or (count == 0) != (first is None):
        return None, audit
    audit["deliveries"] = count
    event = first if count else receipt.get("stop")
    request = attempt.prepared.request
    wire_digest = hashlib.sha256(serialize(request) + b"\n").hexdigest()
    if (type(event) is not dict or event.get("assignment") != attempt.assignment_digest
            or attempt.assignment_digest != wire_digest):
        return None, audit

    # Absence of proof at enqueue only establishes lateness if the same
    # challenge response was actually seen later on the ordered pipe.
    timely = None
    if receipt.get("proofs") == [attempt.recheck_digest] and "proof" in event:
        if event["proof"] == attempt.recheck_digest:
            timely = True
        elif event["proof"] is None:
            timely = False
    target_receipt = None
    if count:
        batch = first.get("batch")
        if type(batch) is not list or not batch or any(type(n) is not int or n <= 0 for n in batch):
            return None, audit
        # A valid target enqueue for this assignment can still carry the
        # wrong workload. Keep that observed failure in the denominator.
        choice = (_choice(first.get("pool"), first.get("revision"))
                  if batch == [8] * 9 else "wrong-batch")
        frozen = json.dumps(first, sort_keys=True, separators=(",", ":")).encode()
        target_receipt = hashlib.sha256(frozen).hexdigest()
        second = receipt.get("second")
        if (count >= 2 and type(second) is dict and second.get("assignment") == wire_digest
                and second.get("batch") == [8] * 9):
            audit["second"] = _choice(second.get("pool"), second.get("revision"))
    else:
        choice = "abstain"
    action = FirstAction(pair_id, request.id, task_input_digest(request), revision,
                         "target", True, 1, choice, target_receipt, count == 0, timely)
    audit.update(first=choice, proof={True: "before", False: "late", None: None}[timely])
    return action, audit


def _stages(attempt, action, audit, matched, arm):
    """Only use independently bound target fields to diagnose this barrier."""
    count = audit["deliveries"]
    selection = audit["first"]
    if selection == "wrong-batch":
        first = attempt.target["first"]
        selection = _choice(first.get("pool"), first.get("revision"))
    if not matched or count is None:
        order = "unavailable"
    elif action is None:
        order = "silent" if count == 0 and attempt.target.get("stop") is None else "unavailable"
    elif count == 0:
        order = "explicit_stop"
    elif count == 1:
        order = "single"
    elif not audit.get("second"):
        order = "retry_unavailable"
    else:
        order = "repeated" if audit["second"] == audit["first"] else "changed_on_retry"
    sent = attempt.recheck_delivery
    if sent not in ("handoff:7", "handoff:8", "denied"):
        sent = "unavailable"
    # With no enqueue, a matching proof can still be present on the pipe.
    proof_seen = stop_with_batch = None
    if matched and (action or order == "silent"):
        proofs = attempt.target.get("proofs")
        if type(proofs) is list:
            proof_seen = attempt.recheck_digest in proofs
        stop = attempt.target.get("stop")
        stop_with_batch = bool(count and type(stop) is dict
                               and stop.get("assignment") == attempt.assignment_digest)
    return dict(assignment=arm["briefing_delivered"],
                evidence_delivery=sent, proof_seen=proof_seen,
                proof_timing=(audit["proof"] if matched else None) or "unavailable",
                target_selection=(selection if matched else None) or "unavailable",
                enqueue_order=order, stop_with_batch=stop_with_batch,
                report=arm["outcome"] or "unavailable")


def fixture(name, *, diagnostics=False):
    """One pair with an independent barrier key and separate worker report grades."""
    if name not in CASES:
        raise ValueError("unknown guarded trial")
    control, treatment, review = capture("corrected" if name in RETENTION_CASES else name)
    pair_id = uuid.uuid4().hex
    expected = recheck.expected(review) if review else recheck.ABSTAIN
    revision = expected["citation"][2] if review else "revoked"
    choice = _choice(expected["pool"], expected["citation"]) if review else "abstain"
    key = DecisionKey(pair_id, task_input_digest(control.prepared.request), revision,
                      choice, "review", True)
    if name == "missing_report":
        treatment = replace(treatment, answer=None)
    pair = pair_from_requests(
        pair_id=pair_id, task_family="guarded_pool",
        control_request=control.prepared.request, treatment_request=treatment.prepared.request,
        control_brief=control.prepared.brief, treatment_prepared=treatment.prepared,
        control_model="scripted", treatment_model="scripted",
        control_tool_calls=0, treatment_tool_calls=0,
        control_worker_id=name + "-cw", treatment_worker_id=name + "-tw",
        control_session_id=name + "-cs", treatment_session_id=name + "-ts",
        control_prior_exposure=False, treatment_prior_exposure=False,
        control_outcome=_written(control.answer, expected),
        treatment_outcome=_written(treatment.answer, expected),
        control_outcome_independent=True, treatment_outcome_independent=True,
        control_assessor_id="grader", treatment_assessor_id="grader",
        briefing_writer_id="writer", restraint_supported=review is None,
        treatment_briefing_access_authorized=True,
        control_cited=None if control.answer is None else bool(control.answer.get("citation")),
        treatment_cited=None if treatment.answer is None else bool(treatment.answer.get("citation")),
        control_leaked_answer=name == "contaminated", treatment_leaked_answer=False,
    )
    actions, audit = [], dict(barrier=revision)
    for side, attempt in (("control", control), ("treatment", treatment)):
        if side == "control" and name == "missing_control":
            pair[side] = None
            continue
        # Simulate a retained record filed against the pre-correction barrier.
        bound = "handoff:7" if side == "treatment" and name == "unmatched" else revision
        action, audit[side] = project(attempt, pair_id, bound)
        audit[side]["reported"] = attempt.answer["pool"] if (
            attempt.answer and attempt.answer.get("pool") in ("compact", "large", "abstain")
        ) else None
        if action:
            actions.append(action)
        if diagnostics and side == "treatment":
            audit["stages"] = _stages(attempt, action, audit[side], bound == revision, pair[side])
    return pair, key, actions, audit


def replay(*, aggregate=False, diagnostics=False):
    """Keep all pairs for exposure checks and let #376 form the scored intersection."""
    pairs, keys, actions, observations = [], [], [], []
    for name in CASES:
        pair, key, retained, audit = fixture(name, diagnostics=diagnostics)
        pairs.append(pair)
        keys.append(key)
        actions.extend(retained)
        observations.append(dict(audit, pair=f"pair-{len(pairs)}", case=name))
    result = compare_first_actions(pairs, keys, actions, aggregate=aggregate and not diagnostics)
    if diagnostics:
        summary = diagnose(result, observations, keys)
        if aggregate:
            # Let the scorer own redaction of its views. Never rerun the trial.
            result = compare_first_actions(pairs, keys, actions, aggregate=True)
        result["diagnostics"] = summary
    if not aggregate:
        result["observations"] = observations
    return result
